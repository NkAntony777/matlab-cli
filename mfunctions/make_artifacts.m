function out = make_artifacts(out_dir, name)
% make_artifacts —— artifact 契约的演示能力：写出文件并在返回值里声明 {role, path}。
%   out = make_artifacts(out_dir, name)
%   返回值里含 artifacts 数组；CLI 会补上每个文件的 sha256 与字节数。
    if nargin < 2 || isempty(name)
        name = 'artifact';
    end
    if nargin < 1 || isempty(out_dir)
        out_dir = pwd;
    end
    if ~exist(out_dir, 'dir')
        mkdir(out_dir);
    end
    p = fullfile(out_dir, [name '.txt']);
    fid = fopen(p, 'w', 'n', 'UTF-8');
    if fid < 0
        error('mc:io', '无法写入文件: %s', p);
    end
    cleaner = onCleanup(@() fclose(fid)); %#ok<NASGU>
    fprintf(fid, 'hello %s\n', name);
    out = struct();
    out.artifacts = struct('role', 'data', 'path', p);
    out.count = 1;
end
