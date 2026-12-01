function e = mc_code_error(err)
% mc_code_error —— 把 evalin 捕获的异常变成结构体（无异常时为空）。
    e = cell(0, 1);
    if isempty(err)
        return;
    end
    item = struct();
    item.identifier = string(err.identifier);
    item.message = string(err.message);
    item.stack = mc_errstack(err);
    e = {item};
end
