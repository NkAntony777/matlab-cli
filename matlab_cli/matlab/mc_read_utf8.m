function s = mc_read_utf8(f)
% 读文件并按 UTF-8 解码。
% 刻意不用 fileread：fileread 跟随系统 ANSI 代码页（中文 Windows ACP=936/GBK），
% 非 ASCII 会解码错；native2unicode 显式指定 UTF-8，与平台代码页无关。
    fid = fopen(f, 'r');
    if fid < 0
        error('mc:io', '无法读取文件: %s', f);
    end
    cleaner = onCleanup(@() fclose(fid)); %#ok<NASGU>
    bytes = fread(fid, Inf, '*uint8');
    % 必须整成一行：native2unicode 保持形状，列向量会被 string() 切成 1xN 字符串数组
    s = string(native2unicode(reshape(bytes, 1, numel(bytes)), 'UTF-8'));
end
