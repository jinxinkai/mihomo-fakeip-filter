# mihomo fake-ip-filter

给 mihomo 用的 fake-ip-filter 合并列表：哪些域名**不要**拿 fake-ip，要拿真实 IP。

成品（每天自动构建）：
- `fakeip-filter.mrs` — `behavior: domain` 的 rule-provider，`format: mrs`（二进制，体积小、加载快），**推荐引用这个**
- `fakeip-filter.list` — 同上，`format: text` 的纯文本版，可直接订阅或粘贴
- `fakeip-filter-classical.yaml` — `behavior: classical` 的版本（`payload:`）
- `reports/latest.md` — 每次构建的增删报告

## 怎么用（只引用 mrs）

```yaml
rule-providers:
  FakeIPFilter:
    type: http
    behavior: domain
    format: mrs
    interval: 86400
    url: https://raw.githubusercontent.com/jinxinkai/mihomo-fakeip-filter/main/fakeip-filter.mrs
    path: ./ruleset/fakeip-filter.mrs

dns:
  enhanced-mode: fake-ip
  fake-ip-filter:
    - "rule-set:FakeIPFilter"
```

`fake-ip-filter` 里 `"rule-set:xxx"` 引用的是上面定义的 rule-provider（只支持 behavior `domain` / `classical`，本仓库是 `domain`）。不想用 mrs 时把 `format` 改回 `text`、URL 换成 `fakeip-filter.list` 即可；也可以直接把 `fakeip-filter.list` 的内容粘进 `dns.fake-ip-filter`。注意它只是 DNS 层面的“拿真实 IP”，不决定走 DIRECT 还是 PROXY，分流还是看 `rules:`。

## Fork 后自己定制

不想改主仓库、想自己加减条目时，Fork 这个仓库再改自己的 Fork：

1. GitHub 页面点 **Fork**，Fork 到自己的账号
2. 在自己 Fork 里点 **Settings → Actions → General**，把 Actions 打开（Fork 默认是禁用的，不开就没有每日自动构建）
3. 在自己 Fork 里改这三个地方（都是纯文本，不用改代码）：
   - 想加一条上游没有的（比如 `+.vertexwan.cn`、`+.vertexwan.com`）：写进 `overlays/manual.list`，一行一条，行尾注释写原因
   - 想去掉一条上游有的：写进 `overlays/exclude.list`，写域名即可（自身及子域都排除）
   - 想换/加一个上游：改 `sources.yaml` 里的一段（id、tier、url、format）
4. 改完不用手动构建：每天 00:00 UTC 自动跑一次，有变化就提交；急着要就去自己 Fork 的 **Actions → update fake-ip-filter → Run workflow** 手动跑一次
5. 配置里把 URL 换成自己 Fork 的 raw 地址，例如 `https://raw.githubusercontent.com/<你的用户名>/mihomo-fakeip-filter/main/fakeip-filter.mrs`，其余照抄上面

不要直接改 `fakeip-filter.list` / `.mrs` / `.yaml` 这些成品文件，每天构建时会按上游 + overlays 重新生成覆盖掉。

## 分层

| 层 | 来源 | 说明 |
| --- | --- | --- |
| 底座 core | v2fly/domain-list-community：`private`、`connectivity-check`、`category-ntp`、`category-stun` | 根上游。`category-ntp` 的 `include:category-ntp-cn/jp` 由构建脚本递归拉取 |
| 手工 core | ShellCrash `public/fake_ip_filter.list`、blackmatrix7 `Lan.list` | ShellCrash 是事实标准，覆盖 NTP/STUN/NCSI/游戏/音乐/QQ 登录等手工部分 |
| 聚合 merged | DustinWin `ruleset_geodata/mihomo-ruleset/fakeip-filter.list` + `private.list`、QuixoticHeart `rule-set/ruleset/meta/domain/fake-ip-filter.list` | DustinWin = NTP + STUN + ShellCrash，每天 03:00 北京时间构建；QuixoticHeart = ShellCrash + OpenClash，每天 07:30 北京时间构建 |
| 交叉核对 crosscheck | VoidInTheShell `void-rules/dist/fake-ip-bypass/mihomo-classical.yaml` | 默认**不进成品**，只进报告核对。体量大（3000+ 行，含游戏/直连类），独有条目经人工确认后放 `overlays/manual.list` |

完整清单和每家的更新节奏见 `sources.yaml`。

## 明确不取的

- **MetaCubeX meta-rules-dat 的 yaml**：不是独立上游，是上面 v2fly 4 个分类的编译产物，取 v2fly 一份即可。另外该仓库没有 `fakeip-filter.yaml`（404）。
- **qichiyuhub/rule 的 `fakeipfilter-cn.list`**：仓库 README 自述“只作为视频演示用途”，16 个 commit，该文件自 2026-08-16 后无更新，内容与 ShellCrash 高度重合，无增量。

## 构建逻辑

`scripts/build.py`，只读 `sources.yaml`，不硬编码上游：

1. 拉取全部启用来源的原始文件，存 `snapshots/<source>.txt`（可离线 `--no-fetch` 重建）
2. 归一化成三类：`suffix`（`+.example.com`）、`exact`（裸域名，只匹配自身）、`wildcard`（含 `*` 的模式，如 `time.*.com`，原样保留）
   - v2fly：`full:` → exact，`domain:` / 裸条目 → suffix，`include:` 递归，`keyword:` / `regexp:` 无法用 domain 列表表达，记入报告不进成品
   - plain：`*.x` / `*.*.x` 剥掉前导 `*.` 后若无 `*` 则归一为 suffix；
          `+.stun.*.*` 这类去掉 `+.` 后仍含 `*` 的，原样当 wildcard 保留；
          `+.x` → suffix；裸条目 → exact
   - classical：`DOMAIN,` → exact，`DOMAIN-SUFFIX,` → suffix，`DOMAIN-KEYWORD` / `DOMAIN-REGEX` → 不进成品
3. 按**有效覆盖**去重，不按字面：`+.example.com` 在，则 `example.com`、`+.sub.example.com` 都丢（和 clash-ai 规则的 `covers()` 同一思路）
4. 应用 `overlays/exclude.list`（排除），再并入 `overlays/manual.list`（手工补充，需在行尾注释写原因）
5. 非法域名记入 `data_error`，不进成品，不静默丢弃
6. 写成品 + `state.json` + `reports/latest.md` / `latest.json`（含每来源原始行数、新增/删除 diff）
7. 有 mihomo 二进制时（`MIHOMO_BIN` 环境变量或 PATH 里的 `mihomo`）再跑 `mihomo convert-ruleset domain text fakeip-filter.list fakeip-filter.mrs` 出二进制版；没有就跳过。转换是确定性的，同一输入每次产出同一字节

```bash
python3 scripts/build.py                        # 正常构建
python3 scripts/build.py --include-crosscheck  # 把 Void-rules 也并入成品（不推荐默认开）
python3 scripts/build.py --no-fetch            # 用 snapshots/ 离线重建
python3 scripts/build.py --check-only          # 只拉取校验，不写成品
```

自动更新：`.github/workflows/update.yml` 每天 00:00 UTC（08:00 北京时间，晚于 DustinWin 和 QuixoticHeart 当天的构建）跑一次，有变化才提交。workflow 里先下载最新版 mihomo 二进制（`MIHOMO_BIN`），再跑构建，所以 `.mrs` 每天跟着成品一起更新；下载失败时构建继续出 `.list` / `.yaml`，只跳过 `.mrs`。

## 本地改动

- 想加一条上游没有的：写进 `overlays/manual.list`，行尾注释写原因
- 想去掉一条上游有的：写进 `overlays/exclude.list`，写域名即可（自身及子域都排除）
- 想换/加一个上游：改 `sources.yaml` 里的一段（id、tier、url、format），不用改代码

## License

MIT。上游各仓库的原始条款见其各自仓库；本仓库只做合并与归一化。

## 友情链接

- [LINUX DO](https://linux.do) — 新的理想型社区
