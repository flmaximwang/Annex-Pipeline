本工具为使用 Annex 管理一个会产生大量数据的设计流程提供工具，可用 uv 安装

annex-pl init: 初始化仓库（.gitattributes 中将 data 文件夹设置为 largefiles）
annex-pl pipeline add: 添加一个 pipeline
annex-pl procedure add: 添加一个步骤，并初始化步骤文件夹：scripts（含 main.sh）、library、node、data（进 annex）、report、README.md
annex-pl check: git annex add 前的安全检查，data/ 下文件数超过阈值（默认 10000）就报错退出
annex-pl pack: 把同目录的大量零碎小文件按大小打包成少量归档，默认参数在项目根目录 config.toml 的 [pack] 里

## 安装

```bash
uv tool install .        # 或开发: uv run annex-pl --help
```

依赖: git、git-annex。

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

十万级的小文件会让 git 仓库坏掉。`annex-pl pack` 把同一目录里的小文件按大小分桶，
再按体积/数量上限切分成少量归档：

```bash
annex-pl pack --dry-run              # 只报告，不写任何东西
annex-pl pack                        # 只打包 pipelines/**/data 下够数的目录
annex-pl pack path/to/dir            # 指定目录（可多个）
annex-pl pack --delete               # 归档校验通过后删除原文件
annex-pl pack --min-files 50 --target-files 500 --target-size 64MiB
```

- 只看“小文件”：大于 `max_size` 的文件不动，符号链接（annex 指针）也不动。
- 按大小分桶（`--no-group-by-size` 可关闭），保证同档大小的文件进同一个归档；
  再按 `target_size` / `target_files` 切成 `packed-<大小档>-NNN.tar.gz`。
- 每个归档写完会重新打开校验成员清单，校验失败就删掉归档并报错，不会丢数据。
- 默认保留原文件；确认无误后用 `--delete` 再跑一次（或配置 `delete_originals = true`）。
- 打包完跑 `annex-pl check`，文件数应降到阈值以下。

### config.toml

`annex-pl init` 会在项目根目录（与 `.git` 同级）生成 `config.toml`：

```toml
[pack]
max_size = "1MiB"        # 小于等于这个大小的文件才会被打包
target_size = "32MiB"    # 每个归档的目标未压缩体积
target_files = 1000      # 每个归档最多多少个文件
min_files = 100          # 自动模式：目录里小文件少于这个数就跳过
format = "tar.gz"        # tar | tar.gz | tar.xz | zip
group_by_size = true     # 先按大小分桶
delete_originals = false # 校验通过后删除原文件
```

命令行参数优先于配置；未知的 `[pack]` 键和非法 size 会直接报错。

## 开发

```bash
uv run --group dev pytest
```
