function c = mc_errstack(err)
% 把 MATLAB 异常栈压成 cell 数组（每项一个字符串），便于 jsonencode。
    c = {};
    if isprop(err, 'stack') && ~isempty(err.stack)
        for k = 1:numel(err.stack)
            s = err.stack(k);
            c{end+1} = sprintf('%s:%d (%s)', s.file, s.line, s.name); %#ok<AGROW>
        end
    end
end
