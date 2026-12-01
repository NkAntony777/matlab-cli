function out = unsupported_output()
% unsupported_output —— 故意返回**不支持的类型**（函数句柄）：
% 验证"不支持的类型显式报错并给 code，绝不静默降级"。
    out = @sin;
end
