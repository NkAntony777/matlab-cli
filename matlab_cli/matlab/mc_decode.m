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
    if isstruct(raw) && numel(raw) ~= 1
        % 顶层必须是标量结构体：{"参数名": 值}（每个字段是一个形参）
        error('mc:input', '入参结构体必须是标量');
    end
    v = mc_dec(raw);
end

function v = mc_dec(v)
% 递归规范化（MATLAB 的 jsondecode 已符合映射表，这里做显式收口与校验）。
%
% ⚠️ 字段值里的 struct **数组**是合法入参：jsondecode 把"同键对象数组"
% （如 [{"x":1},{"x":2}]）解成 1xN struct 数组，映射表 struct/array 行标的是
% in+out supported。以前递归到字段值也要求 numel==1 ⇒ 最自然的"记录列表"
% 形态被 "入参结构体必须是标量" 拒掉（退 1），而异构数组（变 cell）反而能过。
% 标量约束只留在顶层（mc_decode），这里对每个元素只校验字段名。
    if isstruct(v)
        f = fieldnames(v);
        for k = 1:numel(f)
            name = f{k};
            if ~isvarname(name)
                error('mc:input_unsupported', '字段名不是合法 MATLAB 标识符: %s', name);
            end
            for i = 1:numel(v)
                v(i).(name) = mc_dec(v(i).(name));
            end
        end
    elseif iscell(v)
        for k = 1:numel(v)
            v{k} = mc_dec(v{k});
        end
    end
end
