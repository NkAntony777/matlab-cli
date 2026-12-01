function out = greet(name)
% greet —— spike 演示函数：处理非 ASCII 字符串（验证 UTF-8 往返）。
    out = struct();
    out.message = ['你好，' name '！'];
    out.name = name;
    out.length = numel(name);
end
