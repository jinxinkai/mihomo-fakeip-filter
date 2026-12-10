# fake-ip-filter 构建报告 — 2026-12-10T11:52:19Z

成品：suffix 225 / exact 493 / wildcard 30 / 合计 748
新增 7 条，删除 10 条（相对上次成品）
无法表达（keyword/regexp）：158 条；数据错误：2 条

## 来源

- v2fly-private (core): ok，原始 193 行，进成品：True
- v2fly-connectivity-check (core): ok，原始 71 行，进成品：True
- v2fly-category-ntp (core): ok，原始 94 行，进成品：True
- v2fly-category-stun (core): ok，原始 359 行，进成品：True
- shellcrash (core): ok，原始 160 行，进成品：True
- blackmatrix7-lan (core): ok，原始 151 行，进成品：True
- dustinwin-fakeip-filter (merged): ok，原始 554 行，进成品：True
- dustinwin-private (merged): ok，原始 137 行，进成品：True
- quixoticheart-fake-ip-filter (merged): ok，原始 140 行，进成品：True
- void-rules-bypass (crosscheck): ok，原始 3220 行，进成品：False

## 新增

- `ntp.ufe.cz`
- `stdtime.gov.hk`
- `time.chu.nrc.ca`
- `time.hko.hk`
- `time.nrc.ca`
- `time.smg.gov.mo`
- `time.ufe.cz`

## 删除

- `+.ntp.ufe.cz`
- `+.time.nrc.ca`
- `ntp-b.nist.gov`
- `ntp-c.colorado.edu`
- `ntp-d.nist.gov`
- `ntp-wwv.nist.gov`
- `ut1-time.colorado.edu`
- `utcnist.colorado.edu`
- `utcnist2.colorado.edu`
- `utcnist3.colorado.edu`

## 数据错误（未进成品）

- shellcrash: `mijia cloud` — invalid domain
- quixoticheart-fake-ip-filter: `mijia cloud` — invalid domain
