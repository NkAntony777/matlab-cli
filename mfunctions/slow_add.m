function out = slow_add(a, seconds)
% slow_add —— spike 演示函数：故意慢，用于验证 --timeout 的软超时语义。
    pause(seconds);
    out = a + 1;
end
