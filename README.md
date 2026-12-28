本工具为使用 Annex 管理一个会产生大量数据的设计流程提供工具，可用 uv 安装

annex-pl init: 初始化仓库（.gitattributes 中将 data 文件夹设置为 largefiles，并确保 data/ 没被 .gitignore 忽略）
annex-pl pipeline add: 添加一个 pipeline
annex-pl procedure add: 添加一个步骤，并初始化步骤文件夹：scripts（含 main.sh）、library、node、data（进 annex）、report、README.md
annex-pl check: git annex add 前的安全检查，data/ 下文件数超过阈值（默认 10000）就报错退出
annex-pl pack: 把同目录的大量零碎小文件按大小打包成少量归档，默认参数在项目根目录 config.toml 的 [pack] 里
annex-pl unpack: 把已打包的 `packed-*` 归档原地解包还原，校验通过后删除归档与 `packed-index.json`
annex-pl unused: 检查 `git annex unused` 列出的未引用对象是否都已安全保存在归档中，方便放心 `dropunused`

## 安装

```bash
uv tool install .        # 或开发: uv run annex-pl --help
```

依赖: git、git-annex。可选加速工具: `zstd`（推荐，支持多线程压缩/解压；缺失时 Python 3.14+ 自动回退标准库 `tarfile`）、`pigz`（可选，加速 `tar.gz` 多线程压缩/解压；缺失时回退标准库）。

## 目录结构

```
<repo>/
  .gitattributes             # **/data/** 进 annex
  config.toml                # 工具配置（[pack] 等）
  pipelines/<pipeline>/
    README.md
    pipeline.toml            # 有序步骤列表
    01-<procedure>/
      scripts/ library/ node/ data/ report/ README.md
```

每个步骤（procedure）文件夹的功能：

| 路径 | 功能 |
|------|------|
| `scripts/` | 记录实际操作的脚本，包含 `main.sh` 作为 orchestrator，按顺序调用其他脚本 |
| `library/` | scripts 之间可共享的模块 |
| `node/` | 小体积的重要节点数据（直接进 git） |
| `data/` | 批量扫描数据，使用 annex 同步 |
| `report/` | 数据分析报告 |
| `README.md` | 该步骤的说明 |

pipeline 与 procedure 都会生成 `README.md`。步骤文件夹自动编号（`01-`、`02-`…）。`data/.gitkeep` 不进 annex。

## 安全检查

`git annex add` 之前先跑：

```bash
annex-pl check                 # 默认每个 data/ 文件夹最多 10000 个文件
annex-pl check --max-files 1000
```

任何 `pipelines/**/data/` 目录下文件数（递归、含子目录，不含 `.gitkeep`）超过阈值即
退出码 1。十万级的文件数会让 git 仓库直接坏掉，请在 add 之前把批量数据打包成
tar/zip/zarr/hdf5 等少量文件。计数只做目录遍历，不读文件内容，也不调用 annex。

## 打包小文件

十万级的小文件会让 git 仓库坏掉。`annex-pl pack` 以**目录子树**为单位，从最深的目录往上扫：
一个目录（含它下面所有文件）攒够门槛就把这些文件打包成少量归档，归档就写在这个目录里——
原位置不动。目录本身不够门槛时，它下面的零散文件会继续往上一层合并，直到某一层够大为止。

```bash
annex-pl pack --dry-run                 # 只报告，不写任何东西
annex-pl pack                           # 打包 pipelines/**/data 下够门槛的目录
annex-pl pack path/to/dir               # 指定目录（可多个，默认递归子目录）
annex-pl pack --delete                  # 归档校验通过后删除原文件
annex-pl pack --whole                   # 整棵目标目录一起打包（不拆给子目录，仍遵守 min 门槛）
annex-pl pack --min-pack-size 64KiB --max-pack-size 128MiB --max-pack-files 500
annex-pl pack --format tar.gz --compress-level 6 -j 4   # 指定格式、压缩级别与并发预算
```

两个门槛、两个上限，各自**满足其一**即可（`check` 与 `pack` 的所有数量/大小参数均支持设为 `-1` 表示不限制/禁用）：

- `min_pack_files` / `min_pack_size`：任意目录 `A` 按**直接子项 `A/B` 数量**（直接文件 + 含未打包文件的直接子目录，**不递归**展开文件数）达到 `min_pack_files`，或（当 `min_pack_size >= 0` 时）子树总大小达到 `min_pack_size`，就打包。默认 `min_pack_size = -1` 表示禁用体积门槛、仅按数量判断（少量大文件不必打包）；当**两个都设为 `-1`** 时表示**无门槛**（所有含未打包文件的目录均达标）。判断默认是**最深的目录优先**（加 `--whole` 则只在目标根目录整棵判断打包，不拆给子目录）。
- `max_pack_files` / `max_pack_size`：一个归档到文件数上限、或未压缩体积上限，就切下一个；**两个都设为 `-1`** 则无论多大、多少文件都打包成 1 个归档。
- 没有“小文件才打包”的概念了：大文件一样进归档，单个文件超过 `max_pack_size` 就自己一个包。
- 符号链接会被跟随：`git annex add` 之后的 annex 指针，打包进去的是它指向的真实内容。
- 归档名默认是 `packed-NNN.tar.zst`（`format = "tar.zst"`），同目录已有同名就顺延成 `packed-NNN-2.tar.zst`。同时 100% 兼容旧的 `.tar.gz` / `.tar.xz` / `.tar` / `.zip` 归档，新旧格式可在同一目录共存。
- 每个打包目录里生成一个 `packed-index.json`：`archives` 下按归档名记录成员文件与字节数，
  查“某个文件进了哪个包”就在它自己的目录里看；已不存在的归档会在下次写入时自动剔除。
- `annex-pl init` 还会往 `.gitignore` 末尾补 `!**/data/` 和 `!**/data/**`：`git annex add` 会
  **静默跳过**被 ignore 的文件，仓库里常见的 `data` / `batch` / `database` 等忽略规则会让
  data 目录或其子目录进不了 annex；补的否定规则排在后面，后匹配者优先，所以 `data/` 及其下所有
  内容重新对 git 可见。
- `annex-pl init` 会把 `**/data/**/packed-index.json annex.largefiles=nothing` 写进
  `.gitattributes`（排在 `anything` 之后，后匹配者优先），所以索引走普通 git、可直接 grep，
  归档照旧进 annex。
- 归档里的成员保留相对路径（`run0/a.bin`），在归档所在目录运行 `annex-pl unpack`（或 `tar -I zstd -xf` / `tar -xzf`）就能还原整棵子树。
- 已经在归档里的文件（按路径 + 字节数判断，索引存在就算）不会被重复打包；`--delete` 会把它们
  一起删掉，所以重复跑是安全的。
- `--delete` 之后，被搬空的子目录会一并清理掉，只留下归档和索引。
- 每个归档写完会重新打开校验成员清单，校验失败就删掉归档并报错，不会丢数据。
- 默认保留原文件；确认无误后用 `--delete` 再跑一次（或配置 `delete_originals = true`）。
  删掉的原内容仍在 `.git/annex/objects` 里，要腾空间得 `git annex unused` + `git annex dropunused`。
- 打包完跑 `annex-pl check`，文件数应降到阈值以下。

### config.toml

`annex-pl init` 会在项目根目录（与 `.git` 同级）生成 `config.toml`：

```toml
[pack]
min_pack_files = 100      # 目录直接子项 A/B 数 ≥ 它才打包（-1 = 禁用；min 双 -1 = 无门槛）
min_pack_size = -1        # ... 或总大小 ≥ 它（-1 = 禁用；min 双 -1 = 无门槛）
max_pack_files = 1000     # 单个归档文件数上限（-1 = 不限制）
max_pack_size = "256MiB"  # ... 或未压缩体积上限（-1 = 不限制；max 双 -1 = 始终打成 1 个）
format = "tar.zst"        # tar | tar.gz | tar.zst | tar.xz | zip
compress_level = "auto"   # "auto"（zstd=3, gzip=6, xz=6, zip=6）或整数级别（可用 --compress-level 覆盖）
jobs = 0                  # 并发预算：0/"auto" = CPU 核数，1 = 单 worker（可用 -j/--jobs 覆盖）
delete_originals = false  # 校验通过后删除原文件
```

旧配置兼容：省略 `compress_level`/`jobs` 或仍写 `format = "tar.gz"` 的旧 `config.toml` 可继续直接使用；更早的 `min_files` / `target_files` / `target_size` 会被自动映射到新键，`max_size` 和 `group_by_size` 被忽略。
命令行参数优先于配置；未知的 `[pack]` 键、非法 size、越界 `compress_level` 或非法 `jobs` 会直接报错。

## 解包还原

需要把归档重新展开时运行 `annex-pl unpack`：

```bash
annex-pl unpack --dry-run               # 预览将要解包与删除的归档/索引
annex-pl unpack                         # 展开所有 pipelines/**/data 下的 packed-* 并删除归档与 packed-index.json
annex-pl unpack path/to/dir             # 指定目录（默认递归；--no-recursive 仅当前层）
annex-pl unpack path/to/packed-001.tar.zst # 只解包单个归档，并从 packed-index.json 中移除该条目
annex-pl unpack --keep                  # 保留归档文件与 packed-index.json
annex-pl unpack --overwrite             # 目标文件已存在且内容不同时强制覆盖
```

- 安全检查：拒绝越界路径（`..`/绝对路径）和压缩包内的软硬链接；若目标文件已存在且内容完全一致则跳过，内容不同会报错保护（需 `--overwrite`）。
- 兼容 `git-annex` 指针：归档已被 `git annex add` 成软链接时，只要本地有对象内容即可直接解包；若本地缺少对象内容（悬空指针）会明确报错并保留指针与索引，请先 `git annex get`。
- 删除归档软链接后，归档实体仍在 `.git/annex/objects` 中，如需释放空间可运行 `git annex unused` + `git annex dropunused`。

## 检查 unused 对象是否已归档

在执行 `git annex dropunused` 清理 `.git/annex/objects` 之前，可用 `annex-pl unused`（别名 `check-unused`）核对每一条 unused 对象的内容是否真的已进入当前工作区中的 `packed-*` 归档：

```bash
annex-pl unused                         # 扫描仓库内所有 packed-* 归档并校验全部 unused 对象
annex-pl unused path/to/dir             # 只对照指定目录或指定归档检查
annex-pl unused --allow-legacy-pack     # 将 legacy-pack 项（成员以未打包散文件形式留在工作区）也视作安全
annex-pl unused --verbose               # 列出全部 legacy-pack / 缺失条目（默认最多显示 20 条）
annex-pl unused -j 4                    # 指定并发扫描预算（默认 0/"auto" = CPU 核数，1 = 单 worker）
annex-pl unused --json                  # 输出机器可读 JSON（含 safe_drop_numbers 与 safe_drop_ranges）
```

- 按实际内容（字节数 + SHA-256）比对：直接对当前所有可读 `packed-*` 归档内的成员流式计算哈希，不盲信 `packed-index.json`，也兼容 `MD5E` 等非 SHA256E 后端。
- 自动识别“旧归档”：如果某个 unused 对象本身是一个已失效的旧 `packed-*.tar.zst`/`.tar.gz`/`.zip` 等归档（例如重新打包或调参后产生），会拆看它的内部成员是否已全部出现在现行归档中；若其剩余成员仍以未打包的散文件形式存在于工作区，则归类为 `legacy-pack`。
- 全部被归档覆盖时返回退出码 `0` 并提示可直接执行 `git annex dropunused --force all`；若存在缺失或 `legacy-pack` 对象则返回退出码 `1`，同时给出已安全可删的子集编号范围（如 `1-9738 9740-11424`）。

## 开发

```bash
uv run --group dev pytest
```
