function ws = mc_capture_workspace()
% mc_capture_workspace —— 捕获基础工作区的变量（名字 + 类型 + 值）。
% 一次 feval 拿全部，避免逐变量往返。
    ws = cell(0, 1);
    try
        vars = evalin('base', 'whos');
    catch
        return;
    end
    items = cell(0, 1);
    for k = 1:numel(vars)
        name = vars(k).name;
        try
            val = evalin('base', name);
        catch
            val = [];
        end
        item = struct();
        item.name = string(name);
        item.class = string(vars(k).class);
        item.size = string(mat2str(vars(k).size));
        [enc, d] = mc_encode(val);
        item.value = enc;
        items{end+1, 1} = item; %#ok<AGROW>
    end
    if ~isempty(items)
        ws = items;
    end
end
