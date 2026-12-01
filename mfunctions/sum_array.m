function out = sum_array(values)
% sum_array —— 大数据量路径的基准能力：对整段数组求和（只回一个标量）。
%   out = sum_array(values)
% 用途：测量"传参通道"的耗时与内存峰值（回包恒为标量 ⇒ 测的是**入参**通道）。
    out = sum(values(:));
end
