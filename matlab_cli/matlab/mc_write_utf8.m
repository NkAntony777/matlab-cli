function mc_write_utf8(f, txt)
% 以 UTF-8 写文件。与 mc_read_utf8 配对，保证 Python<->MATLAB 双向不经控制台。
    fid = fopen(f, 'w');
    if fid < 0
        error('mc:io', '无法写入文件: %s', f);
    end
    cleaner = onCleanup(@() fclose(fid)); %#ok<NASGU>
    b = unicode2native(char(txt), 'UTF-8');
    fwrite(fid, b, 'uint8');
end
