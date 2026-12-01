function out = types_demo(kind)
% types_demo —— 类型映射表的演示能力：按 kind 返回不同类型的值。
%   kind = "number" | "vector" | "matrix" | "char" | "logical" | "cell" | "struct"
%         | "complex" | "nonfinite" | "datetime"
    if nargin < 1 || isempty(kind)
        kind = "number";
    end
    switch kind
        case "number"
            out = 42;
        case "vector"
            out = [1 2 3 4];
        case "matrix"
            out = [1 2; 3 4];
        case "char"
            out = 'hello';
        case "logical"
            out = true;
        case "cell"
            out = {1, 'two', true};
        case "struct"
            out = struct('a', 1, 'b', 'two');
        case "complex"
            out = 1 + 2i;
        case "nonfinite"
            out = [1 NaN Inf];
        case "datetime"
            out = datetime(2026, 11, 29, 12, 0, 0);
        otherwise
            error('types_demo:unknownKind', '未知的 kind: %s', char(kind));
    end
end
