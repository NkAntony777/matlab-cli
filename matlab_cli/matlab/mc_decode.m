function v = mc_decode(txt)
% mc_decode —— JSON 文本 -> MATLAB 值（严格按冻结的类型映射表）。
%
% 映射表见 matlab_cli/types.py 与 schemas/type-mapping.json：
%   JSON number        -> double（标量/向量/矩阵）
%   JSON array         -> cell（混合）或 double/logical（同质）
%   JSON string        -> char
%   JSON true/false    -> logical
%   JSON object        -> struct
%   JSON null          -> **不支持**（入参由 Python 侧先拦，抛 mc:unsupported）
%
% 数据只走文件，不经控制台：本机 MATLAB 控制台走系统 ANSI 代码页(GBK/936)，
% 非 ASCII 在命令行与标准输出两侧都会坏掉。
    if nargin < 1 || isempty(txt)
        error('mc:input_unsupported', '缺少 JSON 输入');
    end
    try
        raw = jsondecode(char(txt));
    catch err
        error('mc:input_unsupported', 'JSON 解析失败: %s', err.message);
    end
    v = mc_dec(raw);
end

function v = mc_dec(v)
% 递归规范化（MATLAB 的 jsondecode 已符合映射表，这里做显式收口与校验）。
    if isstruct(v)
        if numel(v) ~= 1
            error('mc:input', '入参结构体必须是标量');
        end
        f = fieldnames(v);
        for k = 1:numel(f)
            name = f{k};
            if ~isvarname(name)
                error('mc:input_unsupported', '字段名不是合法 MATLAB 标识符: %s', name);
            end
            v.(name) = mc_dec(v.(name));
        end
    elseif iscell(v)
        for k = 1:numel(v)
            v{k} = mc_dec(v{k});
        end
    end
end
