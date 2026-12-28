"""Method-level gRPC diagnostics with restricted, sanitized server diagnostics."""

from collections import deque
import grpc
import re
from time import monotonic


def server_detail(status, detail):
    if status.name not in {'INVALID_ARGUMENT','FAILED_PRECONDITION','UNIMPLEMENTED','ABORTED',
                            'NOT_FOUND','INTERNAL','DEADLINE_EXCEEDED','PERMISSION_DENIED'}:
        return ''
    if not isinstance(detail,str):
        return ''
    sensitive = (r'(?i)\b(?:password|passwd|secret|bearer|credentials?|cookies?|authorization|'
                 r'(?:private|api|access)[_ -]?key|client[_ -]?secret|(?:access|refresh|id)?[_ -]?token)\b'
                 r'|\b(?:auth|key|cert)\s*[:=]|-----BEGIN|://|[a-z]:\\|@|密码|令牌|凭据|'
                 r'(?:^|\s)/(?:[^ /]+/)+|\b(?:gh[pousr]_|github_pat_|sk-)[a-z0-9_-]+')
    if re.search(sensitive,detail):
        return '[敏感详情已隐藏]'
    uuid_pat = r'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}'
    for value in re.findall(r'[a-zA-Z0-9+/=_-]{32,}',detail):
        if not (value.isalpha() or re.fullmatch(r'[A-Z]+(?:_[A-Z0-9]+)+',value) or re.fullmatch(uuid_pat,value)):
            return '[敏感详情已隐藏]'
    return ' '.join(detail.split())[:300]

from zen_records import utc_now


class GatewayCallError(RuntimeError, grpc.RpcError):
    def __init__(self, method, status, detail=None):
        self.method = method
        self.status = status
        hint = {
            grpc.StatusCode.UNIMPLEMENTED: "当前 ZEN/Gateway 未实现或未注册此方法，不会跳过或自动换接口；请核对 ZEN 版本、API toolkit 是否激活，以及该机型是否提供此服务",
            grpc.StatusCode.INVALID_ARGUMENT: "参数无效。请核对实验 ID（须为本次连接中 Load/Clone 返回的 ID，不是会话 ID）、名称与数值范围",
            grpc.StatusCode.ALREADY_EXISTS: "输出名或对象已存在。请更换输出名，或在 ZEN 中清理同名输出后再试",
            grpc.StatusCode.NOT_FOUND: "指定的实验或对象不存在，请核对名称；这不等于接口未实现",
            grpc.StatusCode.UNAUTHENTICATED: "认证失败，请核对当前 Gateway 控制令牌",
            grpc.StatusCode.PERMISSION_DENIED: "控制类调用被拒绝。请启用 Unsupervised API Mode（ZEN：Tools → Options → ZEN API；ZEN core：主页 API Mode 或 Maintenance → General Options → ZEN API），并确认 ZEN API toolkit 已激活",
            grpc.StatusCode.UNAVAILABLE: "服务不可用，请核对 ZEN 注册状态与 Gateway 转发",
            grpc.StatusCode.DEADLINE_EXCEEDED: "调用超时；若已涉及设备动作，须现场确认动作结束（可用 experiment_status 查询实验是否仍在运行）",
            grpc.StatusCode.INTERNAL: "设备内部错误；可能是目标位置与当前位置相同、超出行程或硬件未就绪——请现场确认状态后换值重试",
            grpc.StatusCode.ABORTED: "服务端中止了该操作；AF 请先确认搜索范围已写入，采图请确认实验配置有效",
        }.get(status, "接口调用失败，请保留诊断记录")
        self.server_detail = detail = server_detail(status, detail)
        if detail:
            hint = f"{hint}。服务端说明：{str(detail)[:300]}"
        super().__init__(f"{method} → {status.name}：{hint}")

    def code(self):
        return self.status

    def details(self):
        return str(self)

    def to_dict(self):
        return {"method": self.method, "code": self.status.name, "message": str(self), "server_detail":self.server_detail}


def diagnostic_from_error(error):
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, GatewayCallError):
            return error.to_dict()
        error = error.__cause__ or error.__context__
    return None


class RpcDiagnosticsMixin:
    def clear_rpc_trace(self):
        self._rpc_trace = deque(maxlen=256)

    def rpc_trace(self):
        return list(getattr(self, '_rpc_trace', ()))

    def _rpc(self, method, call, request, **kwargs):
        capabilities = getattr(self, 'capabilities', None)
        if capabilities is not None and capabilities.unsupported(method):
            self._rpc_record(method, 'UNIMPLEMENTED_CACHED')
            raise GatewayCallError(method, grpc.StatusCode.UNIMPLEMENTED)
        started = monotonic()
        try:
            result = call(request, **kwargs)
        except grpc.RpcError as error:
            wrapped = self._rpc_failure(method, error)
            if getattr(self,'_rpc_trace',None):
                self._rpc_trace[-1].update(duration_ms=round((monotonic()-started)*1000,2),
                                           server_detail=wrapped.server_detail)
            raise wrapped from error
        self._rpc_record(method, 'OK')
        self._rpc_trace[-1]['duration_ms']=round((monotonic()-started)*1000,2)
        return result

    def _rpc_failure(self, method, error):
        if isinstance(error, GatewayCallError):
            return error
        status = error.code() or grpc.StatusCode.UNKNOWN
        self._rpc_record(method, status.name)
        detail = getattr(error,'details',lambda:None)()
        return GatewayCallError(method, status, detail)

    def _rpc_record(self, method, code):
        if not hasattr(self, '_rpc_trace'):
            self.clear_rpc_trace()
        self._rpc_trace.append({"at": utc_now(), "method": method, "code": code})
        capabilities = getattr(self, 'capabilities', None)
        if capabilities is not None and code != 'UNIMPLEMENTED_CACHED':
            capabilities.record(method, code)
