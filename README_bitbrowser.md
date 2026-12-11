# 比特浏览器版 Cloud Shell 半自动验证脚本（含自动登录 + TOTP）

代理、指纹、登录态环境在比特 profile 里配好。脚本负责：拉起窗口 → 自动填邮箱/密码/TOTP 登录 → 点 Cloud Shell → 点 Verify → 识别挑战 → 暂停等你人工过 → 检测成功 → 关窗切下一个。

## 一、环境（Windows 本机）

```bat
pip install playwright requests pyotp -i https://pypi.tuna.tsinghua.edu.cn/simple
```

> chromium 内核不用装，脚本靠 CDP 接管比特自己的内核。

## 二、账号表 accounts_bitbrowser.csv

列：`name,browser_id,email,password,tfa`

```csv
name,browser_id,email,password,tfa
韩国,60f2a32f...,sorilandis@gmail.com,QMrb5YABYE,WDKIMPQL2VSRDYI6NUZVS3QQNOLOONJ3
```

- `name`：随便起，仅用于状态记录。
- `browser_id`：比特窗口 id。**留空就自动新建一个干净窗口**（空指纹随机生成）；填了就用已有窗口。
- `email` / `password`：Google 登录邮箱和短密码。
- `tfa`：TOTP 密钥（每 30 秒变 6 位码那串长码）。脚本实时算码自动填。

> 自动新建默认裸连（noproxy）。要挂代理：`--proxy-type socks5`（http/https/socks5/ssh），但代理的 host/账号密码目前要在比特里配，脚本这版只传类型。

## 三、运行

```bat
:: 先列出所有窗口拿 id
python bitbrowser_verify.py --list

:: 单个（不自动填，打开后手动登）
python bitbrowser_verify.py --profile-id 窗口id

:: 批量（按 CSV 自动建窗口 + 自动填邮箱/密码/TOTP）
python bitbrowser_verify.py --csv accounts_bitbrowser.csv --delay 30

:: 自动建窗口但走 socks5 代理
python bitbrowser_verify.py --csv accounts_bitbrowser.csv --proxy-type socks5 --delay 30
```

## 四、自动登录流程

1. 打开控制台，若跳到登录页，自动填邮箱 → Next。
2. 填密码 → Next。
3. 遇到 TOTP 验证码输入框，实时算 6 位码自动填。
4. 若出现滑块、设备确认、"Try another way" 等，脚本停下，等你在浏览器手动完成后按 Enter。

## 五、注意

- TOTP 密钥格式不一定被 Google 认，先拿一个账号实登验证；失败就改手动登。
- 脚本不代过人脸/扫码/设备确认/外发短信，这些仍要真人真卡。
- 反复触发 verify 会消耗账号信任分、进风控冷却，别空跑刷。
- 成功判定靠页面文案，Google 改文案就在顶部 `SUCCESS_MARKERS` 补关键词。

> （注：部分内容由豆包 AI 生成）