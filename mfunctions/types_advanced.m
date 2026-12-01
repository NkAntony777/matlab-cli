function out = types_advanced(kind)
% types_advanced —— 类型桥的**高级类型**演示：table / timetable / categorical / sparse。
%   kind = "table" | "timetable" | "categorical" | "sparse" | "cellstr" | "nested"
    if nargin < 1 || isempty(kind)
        kind = "table";
    end
    switch kind
        case "table"
            out = table([1; 2; 3], ["a"; "b"; "c"], ...
                'VariableNames', {'num', 'label'});
        case "timetable"
            tt = timetable(seconds([1; 2]), [10; 20], ...
                'VariableNames', {'value'});
            out = tt;
        case "categorical"
            out = categorical(["low"; "high"; "low"], ...
                ["low", "medium", "high"]);
        case "sparse"
            out = sparse([1 2], [3 4], [7 8], 4, 4);
        case "cellstr"
            out = {'alpha'; 'beta'; 'gamma'};
        case "nested"
            out = struct();
            out.inner = struct('a', 1, 'b', {{'x', 'y'}});
            out.list = {1, 'two', true};
        otherwise
            error('mc:input', '未知的 kind: %s', char(kind));
    end
end
