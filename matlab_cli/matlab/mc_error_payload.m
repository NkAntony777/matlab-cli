function p = mc_error_payload(err, extra)
% mc_error_payload —— 把 MATLAB 异常变成统一的失败信封片段（字段赋值，禁 struct()）。
%   extra : 可选 struct，字段并入结果（如 output_index 点名是第几个返回值
%           编码失败）。Python 侧会把它透进 error.detail。
    p = struct();
    p.ok = false;
    p.identifier = string(err.identifier);
    p.message = string(err.message);
    p.error_class = string(mc_error_class(err));
    p.stack = mc_errstack(err);
    if nargin > 1 && isstruct(extra)
        f = fieldnames(extra);
        for k = 1:numel(f)
            p.(f{k}) = extra.(f{k});
        end
    end
end
