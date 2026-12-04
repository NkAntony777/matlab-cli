function [v, diag] = mc_encode(v)
% mc_encode —— MATLAB 值 -> JSON 可表达的形态（严格按冻结的类型映射表）。
%
% 支持级别三档（与 schemas/type-mapping.json 逐字对应）：
%   supported    完全支持
%   partial      部分支持：**降级必然记进 diag**（CLI 侧变成 warnings[]）
%   unsupported  不支持：抛 mc:unsupported -> OUTPUT_TYPE_UNSUPPORTED（退出码 4）
%
% 覆盖的 MATLAB 类型（完整清单见 CONTRACT.md `4）：
%   数值(标量/向量/矩阵/N维)、char、logical、cell、cellstr、string、
%   struct(含嵌套/数组)、table、timetable、categorical、datetime、duration、
%   sparse、complex
% 明确不支持（显式报错并给 code，不静默降级）：
%   function_handle、classdef 对象、gpuArray
%
% ⚠️ 绝不用 struct('f', v) 构造输出结构体：MATLAB 遇到 cell 值会
%    **静默变成结构体数组**，jsonencode 于是输出数组而不是对象。
    diag = {};
    [v, diag] = mc_enc(v, diag);
end

function [v, diag] = mc_enc(v, diag)
    % ---- 顺序敏感：先判"特殊类"，再判通用类 ----
    if isa(v, 'function_handle')
        error('mc:unsupported', 'function_handle 无法编码为 JSON');
    elseif isa(v, 'gpuArray')
        error('mc:unsupported', ...
            'gpuArray 无法编码为 JSON（GPU 数组需专用传输通道，本 CLI 不静默降级）');
    elseif isa(v, 'table')
        % 注意：table/timetable/categorical 都是"对象"，必须**先于** isobject 判定
        [v, diag] = mc_enc_table(v, diag, 'table');
    elseif isa(v, 'timetable')
        [v, diag] = mc_enc_table(v, diag, 'timetable');
    elseif isa(v, 'categorical')
        [v, diag] = mc_enc_categorical(v, diag);
    elseif issparse(v)
        [v, diag] = mc_enc_sparse(v, diag);
    elseif isa(v, 'string')
        % 注意：MATLAB 的 string **也是对象**，必须先于 isobject 判定
        [v, diag] = mc_enc_string(v, diag);
    elseif isa(v, 'datetime')
        % datetime/duration 也是"对象"，必须先于 isobject 判定
        v = mc_enc_datetime(v);
        diag{end+1} = mkdiag('DATETIME_AS_STRING', ...
            'datetime 按 ISO 8601 字符串输出（时区/精度信息可能丢失）');
    elseif isa(v, 'duration')
        v = mc_enc_duration(v);
        diag{end+1} = mkdiag('DURATION_AS_STRING', ...
            'duration 按字符串输出');
    elseif isobject(v)
        error('mc:unsupported', ...
            sprintf('classdef 对象（%s）无法通用 JSON 化', class(v)));
    elseif isnumeric(v) || islogical(v)
        [v, diag] = mc_enc_numeric(v, diag);
    elseif ischar(v)
        if size(v, 1) > 1
            v = reshape(v, 1, numel(v));
            diag{end+1} = mkdiag('CHAR_MATRIX_FLATTENED', ...
                'char 矩阵被拼成单个字符串（列结构丢失）');
        end
    elseif iscell(v)
        for k = 1:numel(v)
            [v{k}, diag] = mc_enc(v{k}, diag);
        end
    elseif isstruct(v)
        [v, diag] = mc_enc_struct(v, diag);
    end
end

function [v, diag] = mc_enc_numeric(v, diag)
    if ~isreal(v)
        c = struct();
        c.real = real(v);
        c.imag = imag(v);
        v = c;
        diag{end+1} = mkdiag('COMPLEX_AS_OBJECT', ...
            '复数已按 {real, imag} 编码（JSON 无复数类型）');
    end
    if (isa(v, 'double') || isa(v, 'single')) && ~isempty(v)
        if any(~isfinite(v(:)))
            diag{end+1} = mkdiag('NON_FINITE_AS_NULL', ...
                'NaN/Inf 按 JSON 惯例记为 null');
        end
    end
    if isa(v, 'int64') || isa(v, 'uint64')
        % 必须先按整数原值判定：double(2^53+1) 会舍入成 2^53，
        % 转 double 后再比较会漏诊；也不能 abs(intmin)。
        limit = flintmax('double');
        if isa(v, 'int64')
            overflow = any(v(:) > limit) || any(v(:) < -limit);
        else
            overflow = any(v(:) > limit);
        end
        if overflow
            diag{end+1} = mkdiag('INT64_PRECISION', ...
                'int64/uint64 超出 JSON double 的 2^53 精确整数范围，精度可能丢失');
        end
    end
end

function [v, diag] = mc_enc_string(v, diag)
    if ~isscalar(v)
        miss = ismissing(v);
        if any(miss(:))
            v(miss) = "";
            diag{end+1} = mkdiag('STRING_ARRAY_MISSING', ...
                'string 数组里的 missing 记为空字符串');
        end
        % string 数组 -> cell of char（jsonencode 对 cell 最友好）
        v = cellstr(v(:).');
    elseif ismissing(v)
        v = "";
        diag{end+1} = mkdiag('STRING_ARRAY_MISSING', ...
            'missing 字符串记为空字符串');
    end
end

function [v, diag] = mc_enc_struct(v, diag)
    if numel(v) == 1
        f = fieldnames(v);
        for k = 1:numel(f)
            [v.(f{k}), diag] = mc_enc(v.(f{k}), diag);
        end
    else
        % MATLAB 结构体数组的字段集天然一致：给任一元素加字段，会给所有
        % 元素补上该字段并置空。这里仍计算并集作为防御兜底；正常 MATLAB
        % 输出路径不会触发 STRUCT_ARRAY_FIELD_MISMATCH（契约 §4）。
        allNames = {};
        for i = 1:numel(v)
            f = fieldnames(v(i));
            for k = 1:numel(f)
                if ~any(strcmp(allNames, f{k}))
                    allNames{end+1} = f{k};
                end
            end
        end
        mismatch = false;
        for i = 1:numel(v)
            f = fieldnames(v(i));
            if numel(f) ~= numel(allNames) || ~all(ismember(f, allNames))
                mismatch = true;
            end
        end
        if mismatch
            diag{end+1} = mkdiag('STRUCT_ARRAY_FIELD_MISMATCH', ...
                '结构体数组各元素字段集不一致，已按并集补空值（缺失字段记 []）');
        end
        items = cell(1, numel(v));
        for i = 1:numel(v)
            item = struct();
            for k = 1:numel(allNames)
                if isfield(v(i), allNames{k})
                    [val, diag] = mc_enc(v(i).(allNames{k}), diag);
                else
                    val = [];
                end
                item.(allNames{k}) = val;
            end
            items{i} = item;
        end
        v = mc_cell2struct(items);
    end
end

function [v, diag] = mc_enc_sparse(v, diag)
    [i, j, s] = find(v);
    out = struct();
    out.format = 'sparse';
    out.rows = size(v, 1);
    out.cols = size(v, 2);
    out.nnz = numel(s);
    out.i = reshape(i, 1, numel(i));
    out.j = reshape(j, 1, numel(j));
    out.v = reshape(s, 1, numel(s));
    v = out;
    diag{end+1} = mkdiag('SPARSE_AS_TRIPLET', ...
        '稀疏矩阵按 (i, j, v) 三元组编码（避免稠密化撑爆内存）');
end

function [v, diag] = mc_enc_table(v, diag, kind)
    names = v.Properties.VariableNames;
    cols = struct();
    types = struct();
    for k = 1:numel(names)
        col = v.(names{k});
        [enc, diag] = mc_enc(col, diag);
        cols.(names{k}) = enc;
        types.(names{k}) = string(class(col));
    end
    out = struct();
    out.kind = string(kind);
    out.columns = cols;
    out.column_types = types;
    out.row_count = height(v);
    if strcmp(kind, 'timetable')
        % 时间列按 datetime/duration 规则编码，诊断同样要带回（以前只取了
        % 第一个返回值，DATETIME_AS_STRING / DURATION_AS_STRING 被静默丢掉）
        [out.time, diag] = mc_enc(v.Time, diag);
    end
    v = out;
    diag{end+1} = mkdiag('TABLE_AS_OBJECT', ...
        sprintf('%s 编码为 {kind, columns, column_types, row_count}（不是 MATLAB 原生表结构）', kind));
end

function [v, diag] = mc_enc_categorical(v, diag)
    cats = categories(v);
    miss = ismissing(v);
    strs = strings(1, numel(v));
    for k = 1:numel(v)
        if miss(k)
            strs(k) = "";
        else
            strs(k) = string(char(v(k)));
        end
    end
    out = struct();
    out.values = strs;
    out.categories = cellstr(cats(:));
    v = out;
    diag{end+1} = mkdiag('CATEGORICAL_AS_STRINGS', ...
        'categorical 编码为 {values, categories}（分类信息保留，缺失值记空串）');
end

function v = mc_enc_datetime(v)
    % MATLAB 格式记号：**MM=月、mm=分钟、ss=秒**（大写 SS 是小数秒！）。
    % 历史 bug（P0-3）：格式串写成 'yyyy-mm-dd''T''HH:MM:SS'（月/分用反）——
    % MATLAB 只发 **warning** 不报错，char() 产出的却是**看似合法的错值**
    % （实测 '2026-00-29T12:11:00'：月/分/秒全不对）而调用照常 exit 0
    % ⇒ 静默降级，不可接受。
    % 现在：① 记号写对；② 编码期间 MATLAB 一发 warning 就显式失败
    % （坏格式记号必然触发 warning）；③ 产出必须能按同一格式回读
    % （固定点校验）；④ 抛错/空串同样显式失败。全部映射为
    % mc:unsupported -> OUTPUT_TYPE_UNSUPPORTED（退出码 4），绝不静默丢值。
    fmt = 'yyyy-MM-dd''T''HH:mm:ss';
    % 整个数组**一次**编码（以前逐元素 char() + 两次 lastwarn()：1e5 个时间戳
    % 要几十万次解释器调用）；语义不变——任何 warning / 空串 / NaT 错编都显式失败。
    strs = mc_enc_datetime_str(v, fmt);
    mc_enc_datetime_verify(v, strs, fmt);
    if isscalar(v)
        v = strs;
    else
        v = cellstr(strs);
    end
end

function strs = mc_enc_datetime_str(d, fmt)
    % 编码。warning 捕获是关键：MATLAB 对坏格式记号**只 warning
    % 不报错**（这正是静默降级的入口），所以编码期间任何 warning 都算失败。
    try
        lastwarn('');
        strs = reshape(string(char(d, fmt)), 1, []);
    catch err
        error('mc:unsupported', ...
            'datetime 编码失败（char() 抛错，格式 ''%s''）：%s', ...
            fmt, err.message);
    end
    [wmsg, ~] = lastwarn();
    if ~isempty(wmsg)
        error('mc:unsupported', ...
            ['datetime 编码时 MATLAB 发出警告（%s）：格式 ''%s'' 不被接受。' ...
             'MATLAB 对坏格式只发 warning 不报错，放行它就是静默降级'], ...
            wmsg, fmt);
    end
    if any(ismissing(strs) | strlength(strs) == 0)
        error('mc:unsupported', ...
            ['datetime 编码失败：格式 ''%s'' 对 %s 产出空字符串' ...
             '（MATLAB 对此只发 warning 不报错，属静默降级形态）'], ...
            fmt, class(d));
    end
    nat = reshape(isnat(d), 1, []);
    if any(nat)
        % 整个数组一起 char() 时，NaT 会被**补空格**对齐到其它元素的宽度
        % （'NaT                '）；逐元素转时不会。先去掉补齐再比对，并把输出
        % 归一成 "NaT"（与以前的逐元素结果一致）。
        if any(strtrim(strs(nat)) ~= "NaT")
            error('mc:unsupported', ...
                'datetime 编码自校验失败：NaT 编码成 ''%s''', strtrim(strs(find(nat, 1))));
        end
        strs(nat) = "NaT";
    end
end

function mc_enc_datetime_verify(d, strs, fmt)
    % 回读校验（固定点）：编码串必须能按**同一**格式解析回来再编码成
    % 同一个串。月/分记号错位在这一步现形（错值串按正确格式解析会报错
    % 或对不上）。NaT 元素跳过（datetime 解析不认 'NaT' 字面量）。
    try
        dv = d(:);
        sv = strs(:);
        valid = ~isnat(dv);
        if ~any(valid)
            return;
        end
        sv = sv(valid);
        back = datetime(sv, 'InputFormat', fmt);
        again = string(char(back, fmt));
        mismatch = (again ~= sv);
        if any(mismatch)
            k = find(mismatch, 1);
            error('mc:unsupported', ...
                ['datetime 编码自校验失败：%s 编码出 ''%s''，' ...
                 '按 ''%s'' 回读再编码得到 ''%s'''], ...
                char(dv(valid(k)), 'yyyy-MM-dd HH:mm:ss'), sv(k), ...
                fmt, again(k));
        end
    catch err
        if startsWith(err.identifier, 'mc:unsupported')
            rethrow(err);
        end
        error('mc:unsupported', ...
            'datetime 编码自校验失败（按 ''%s'' 回读抛错）：%s', ...
            fmt, err.message);
    end
end

function v = mc_enc_duration(v)
    % 整个数组一次 char()（以前逐元素循环），输出形状与以前一致（1xN）
    strs = reshape(string(char(v)), 1, []);
    if isscalar(v)
        v = strs;
    else
        v = cellstr(strs);
    end
end

function d = mkdiag(code, msg)
    d = struct();
    d.code = string(code);
    d.message = string(msg);
end
