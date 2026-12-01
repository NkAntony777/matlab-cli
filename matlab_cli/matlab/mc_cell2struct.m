function s = mc_cell2struct(c)
% mc_cell2struct —— 把 cell（每个元素一个 struct）转成**结构体数组**。
% 用 fieldname 逐字段赋值，避免 struct() 的"cell 变结构体数组"坑
% 以及字段不齐时报错的问题。
    s = struct();
    if isempty(c)
        return;
    end
    names = fieldnames(c{1});
    for i = 1:numel(names)
        s.(names{i}) = cell(1, numel(c));
    end
    for k = 1:numel(c)
        for i = 1:numel(names)
            if isfield(c{k}, names{i})
                s(k).(names{i}) = c{k}.(names{i});
            else
                s(k).(names{i}) = [];
            end
        end
    end
end
