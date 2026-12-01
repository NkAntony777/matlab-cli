function p = mc_error_payload(err)
% mc_error_payload —— 把 MATLAB 异常变成统一的失败信封片段（字段赋值，禁 struct()）。
    p = struct();
    p.ok = false;
    p.identifier = string(err.identifier);
    p.message = string(err.message);
    p.error_class = string(mc_error_class(err));
    p.stack = mc_errstack(err);
end
