# 会诊身份补验与临时资料交付

虚构本地医疗点及合作会诊站只交换类别、短文本和状态。记录中的时间是演练启动后的秒数，临床资料不包含真实诊断或患者信息。所有记录均为合成资料。

## 合作方输入

- `registry` 对应病例和补录的核身材料。
- `floor` 对应临时处置和接案排班。
- `patient` 对应本人授权和撤回记录。
- `consult` 对应远程会诊接案、请求和收件流水。

`data/observations.jsonl` 每行是一份来件。`record_id` 为本资料集的来件编号，`relates_to` 为与它关联的其他来件，业务对象编号在 `payload` 中。`observed` 是接到来件的时间，来源提供的业务时刻可能早于它。相同业务流水可以有两份记录，后到的一份可能只补充实际收到的时间，`unknown` 表示来源尚不能确认发生与否。时段取含起点、不含终点的区间。样本中自称的动作或待处理请求只表示提出了请求。

病例编号 `local_no` 在医疗点内使用。补录资料中的 `person` 是核身后的人员代号。有关联的检查项目共享 `group`，合成记录不包含临床真实信息。处置时间均为演练启动后的秒数。收件的 `received_at` 属于会诊端，与补登时刻分开。

## 本地资料端

使用 Python 3.11 标准库，在项目根目录运行。这个端口提供只读合作方资料。

```sh
python3 transcript.py --port 8091
```

`GET /sources` 返回来件来源。`GET /observations` 返回全部已载入的样本，使用 `source` 可按来件方筛选，`through` 可限定截至哪个观测时刻。直接读文件和读接口使用同一数据格式。

```sh
python3 -m unittest -v
```

## 本地协作服务

`collab.py` 只依赖标准库，在只读取件端之上实现登记补验、授权判定、成套交付、
收件流水与三类角色视图。全部资料仍是类别标签加虚构短文本。

```sh
python3 collab.py            # 演练叙事：按时间线演示各规则如何生效
python3 collab.py --port 8092
```

只读 HTTP 入口（均返回 JSON）：

- `GET /cases` 与 `GET /cases/<case_id>`：合成病例与按人合并后的来源段。
- `GET /retrieves/<retrieve_id>`：对一次会诊调取给出每条记录的判定与交付确认。
- `GET /persons/<person>`：患者本人视图（使用范围、撤回结果、实际收件）。
- `GET /reviews/<retrieve_id>`：隐私负责人复核（当时证据、是否需纠正及理由）。
- `GET /liaisons/<liaison_id>`：随队联络人只能看到送达状态，归属字段脱敏。
- `GET /staff?doctor=<id>&case=<id>&at=<秒>`：当班医护视图（份额、收件、缺的资格）。

判定状态是稳定声明的最少类别：`allowed`、`pending:supplementary-license`、
`blocked:scope-unclear`、`blocked:relink`、`denied:no-basis`、
`denied:qualification`、`denied:off-duty`、`denied:consent`、
`denied:emergency-ended`。时段均为含起点、不含终点。

### 规则落点

- 登记入口接受临时就诊号，身份事后补验；只有 `identity-link` 核身岗能确认编号同一，
  合并后每段诊疗保留站点、临时号、负责组与来源（`register_encounter`、
  `confirm_identity`、`folder`）。临时编号本身不产生授权。
- 普通会诊同时要求本单位认证且未过期的派驻资格、当班接任（含交班链）与患者同意；
  紧急登记须由独立资格证明与同组现场接案证据共同确认，类别最少、理由和期限可事后审阅。
- 成套记录按组判定：只获准其一时整套进入 `pending:supplementary-license`，
  不会交付会被误读为完整结果的片段；交付端按 `delivery_ref` 分别确认，
  `unknown` 表示仍在路上，重复来件去重并保留实际收到时刻。
- 记录手工关联到新病例后，若原紧急授权对应另一别名或另一负责组，原临时访问转为
  `blocked:relink`；已合法交付部分在隐私复核中保留当时身份证明、授权依据与收件事实。
- 范围未查清的病例下一次交付为 `blocked:scope-unclear`，已确知的当前患者可独立获准处置。
- 撤回不改写已结束的会诊与收件，也不恢复已到期的紧急依据；交班后旧当班人的新请求被拒。
- 联络人只有联系送达查询权，患者归属脱敏，借撤回或重新挂号探查归属会被拒绝。

规则测试在 `tests/test_collab.py`，与原资料端测试一起由 `python3 -m unittest -v` 运行。
