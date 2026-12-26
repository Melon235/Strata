# p2.5-experiment 发布复验

用于本版的[构建器](../delivery/release.py)不创建远端引用或标签。公开树只增加一个单父提交，父为 `871e45b2fe0bf71a6e69163cb7d5487072d5b03a`。保留该提交已有文件和公开历史，保留其原有内部目录原字节，不引入新的内部工作记录。不得把本机后续研究分支直接合并或推入公开仓库。

## 交付物

- `Strata-p2.5-experiment.tar.gz` 内为一个同名顶层目录，含源码、测试、依赖版本、文档和[公开脱敏实验](experiments.md)。旧公开基线的过程目录也不在附件中。没有 Git 元数据、依赖目录、缓存、历史运行原件或用户配置。
- 同名 `.sha256` 附件用于传输校验。先从独立的签发记录核对提交、目录树、[审核清单](../delivery/public.sha256)和附件摘要。清单逐项锁公开文件字节，自身由提交和另行核准的摘要绑定。

## 用受审 Git 检出重建

使用包含父对象的完整公开检出，Linux、CPython 3.11 及相同 zlib。以审核确认的 40 位提交号和清单 SHA-256 作为 `PUBLIC_COMMIT`、`REVIEWED_INDEX`，勿从未信任的包自行推定它们。构建器只读取 Git 对象，拒绝目录链接和非普通文件。文件顺序、模式、时间戳和压缩头固定。构建后用相同环境逐字节核对。

```bash
git rev-parse "$PUBLIC_COMMIT^{tree}"
git show -s --format='%P' "$PUBLIC_COMMIT"
git diff --check "$PUBLIC_COMMIT^" "$PUBLIC_COMMIT"
sha256sum delivery/public.sha256
sha256sum -c --quiet delivery/public.sha256
OUT="$(mktemp -d)"
python3.11 -I -B -S delivery/release.py build "$PUBLIC_COMMIT" "$REVIEWED_INDEX" "$OUT/assets"
python3.11 -I -B -S delivery/release.py verify "$PUBLIC_COMMIT" "$REVIEWED_INDEX" "$OUT/assets"
```

## 验收附件

确认独立审核的摘要与附件相同后，再在空白目录解压。若是下载的附件，将 `OUT/assets` 换成实际位置。

```bash
(cd "$OUT/assets" && sha256sum -c Strata-p2.5-experiment.tar.gz.sha256)
mkdir "$OUT/unpacked"
tar -xzf "$OUT/assets/Strata-p2.5-experiment.tar.gz" -C "$OUT/unpacked"
cd "$OUT/unpacked/Strata-p2.5-experiment"
sha256sum -c --quiet delivery/public.sha256
python3.11 -I -B -S delivery/recount.py --public-code
python3.11 -I -B -S delivery/bank.py selftest
python3.11 -I -B -S tests/test_public_delivery.py
```

## 内部制备边界

制备方另在受控研究历史中执行 `delivery/release.py snapshot`，按内部 SHA、批准清单摘要、全新仓库外目录与固定 UTC 时间戳生成独立的单父本地副本，仅向该副本读取既有公开基线。公开版固定根改为示例位置，不能用于内部历史审核。四处运行代码的摘要差异见[原始与公开版本映射](../experiments/versions.json)，另整理了两份旧入口说明与勘察文档的本机路径。依赖内部资产的宿主演练脚本不进入本版，公开单测可独立运行。不得尝试用公开快照代替内部代码验证旧费用或原始回执。最终由独立审查者复核新增提交及附件，协调方确认目标远端、快进条件和标签状态。
