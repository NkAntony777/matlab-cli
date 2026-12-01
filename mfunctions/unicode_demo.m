function out = unicode_demo(text)
% unicode_demo —— 非 ASCII 往返：验证 UTF-8 文件通道没有退化。
    if nargin < 1 || isempty(text)
        text = '世界';
    end
    out = struct();
    out.echo = text;
    out.upper = upper(text);
    out.length = numel(text);
end
