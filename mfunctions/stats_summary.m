function out = stats_summary(values)
% stats_summary —— spike 演示函数：返回结构体（演示结构化出参）。
    values = values(:);
    out = struct();
    out.count = numel(values);
    out.mean = mean(values);
    out.median = median(values);
    out.std = std(values);
    out.min = min(values);
    out.max = max(values);
end
