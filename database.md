# 学习用数据库信息

## 连接信息（PostgreSQL · Docker 容器）

| 参数 | 值 |
|------|-----|
| 容器名 | `llm-postgres` |
| 镜像 | `postgres:16` |
| Host | `localhost` |
| Port | `5432` |
| Database | `llm_learning` |
| User | `llmuser` |
| Password | `llmpass123` |
| 数据持久化 | Docker volume `llm-postgres-data` |

```
# Python 连接字符串
postgresql://llmuser:llmpass123@localhost:5432/llm_learning
```

### 常用 Docker 命令

```powershell
docker start llm-postgres                                          # 启动
docker stop llm-postgres                                           # 停止
docker exec -it llm-postgres psql -U llmuser -d llm_learning      # 进入命令行
docker logs llm-postgres                                           # 查看日志
```

---

## 数据表说明

业务背景：上海六晶科技股份有限公司的成本分析数据，涵盖产品入库成本、采购订单、产品成本明细、工艺路线和物料清单。

---

### 1. `stock_product_costs` —  产品成本明细（入库成本明细）


| 字段名 | 类型 | 中文含义 |
|--------|------|---------|
| company_name | TEXT | 公司名称 |
| finished_year | INTEGER | 完工年度 |
| finished_month | INTEGER | 完工月份 |
| production_order_number | TEXT | 生产工单号 |
| inventory_code | TEXT | 产品编码 |
| inventory_name | TEXT | 产品名称 |
| inventory_category | TEXT | 产品类别 |
| cost_type | TEXT | 成本类型（材料费用 / 人工费用 / 变动制造费用 / 固定制造费用 / 委外加工费用 / 废品分摊） |
| quantity | NUMERIC | 入库数量 |
| unit_cost | NUMERIC | 单位成本 |
| total_cost | NUMERIC | 总成本金额 |

> 用途：分析产品成本构成与趋势，是成本分析的核心明细表。

---

### 2. `inventory_detail_account_inbound_cost` — 入库成本汇总

行数：49,028 | 

| 字段名 | 类型 | 中文含义 |
|--------|------|---------|
| company | TEXT | 公司名称 |
| year | INTEGER | 年度 |
| month | INTEGER | 月份 |
| production_order_number | TEXT | 生产工单号 |
| inventory_code | TEXT | 产品编码 |
| inventory_name | TEXT | 产品名称 |
| inventory_category | TEXT | 产品类别 |
| income_quantity | NUMERIC | 入库数量 |
| income_amount | NUMERIC | 入库金额 |

> 用途：汇总维度的入库成本，适合按年度/月度/工单分析单位成本趋势。

---

### 3. `purchase_order` — 采购订单

行数：40,594 | 原文件：`purchase_order.sql`

| 字段名 | 类型 | 中文含义 |
|--------|------|---------|
| company | TEXT | 公司名称 |
| serial_number | TEXT | 流水号 |
| purchase_order_number | TEXT | 采购订单号 |
| document_date | DATE | 单据日期 |
| creation_time | TEXT | 创建时间 |
| review_time | TEXT | 审核时间 |
| inventory_code | TEXT | 物料编码 |
| inventory_name | TEXT | 物料名称 |
| inventory_category | TEXT | 物料类别 |
| supplier_code | TEXT | 供应商编码 |
| supplier_name | TEXT | 供应商名称 |
| quantity | NUMERIC | 采购数量 |
| local_currency_unit_price | NUMERIC | 本币单价 |
| local_currency_net_amount | NUMERIC | 本币净额 |
| tax_amount | NUMERIC | 税额 |
| local_currency_total_amount | NUMERIC | 本币含税总额 |
| foreign_currency_unit_price | NUMERIC | 外币单价 |
| foreign_currency_amount | NUMERIC | 外币金额 |

> 用途：查询各物料的历史采购单价，用于成本拆解时的材料单价参考。

---

### 4. `routing` — 工艺路线

行数：11,929 | 原文件：`工艺路线.sql`

| 字段名 | 类型 | 中文含义 |
|--------|------|---------|
| company | TEXT | 公司名称 |
| material_code | TEXT | 物料编码（产品编码） |
| material_name | TEXT | 物料名称 |
| work_center | TEXT | 工作中心代码 |
| work_center_name | TEXT | 工作中心名称 |
| is_last_operation | TEXT | 是否末道工序（是/否） |
| operation_description | TEXT | 工序说明 |
| operation_line_number | TEXT | 工序行号（从小到大排序） |
| operation_code | TEXT | 工序代号 |
| work_hours_minutes | NUMERIC | 工序作业时间（字段名含"分钟"，实际单位为**小时**，工时成本按 150 元/小时计算） |
| department_code | TEXT | 部门代码 |
| department_name | TEXT | 部门名称 |
| resource_name | TEXT | 资源名称（设备/工种） |
| version_code | TEXT | 版本代号 |

> 用途：计算产品工序成本，工序成本 = work_hours_minutes × 150。

---

### 5. `bom_explosion` — 物料穿透（BOM 展开）

行数：15,827 | 原文件：`物料穿透.sql`

| 字段名 | 类型 | 中文含义 |
|--------|------|---------|
| company | TEXT | 公司名称 |
| parent_material_code | TEXT | 母件编码（成品/半成品编码） |
| parent_material_name | TEXT | 母件名称 |
| parent_material_spec | TEXT | 母件规格型号 |
| parent_material_unit | TEXT | 母件单位 |
| child_material_code | TEXT | 最终子件编码（原材料编码） |
| child_material_name | TEXT | 最终子件名称 |
| child_material_spec | TEXT | 最终子件规格型号 |
| child_material_unit | TEXT | 最终子件单位 |
| child_material_quantity | NUMERIC | 最终子件使用数量（生产单位母件所需） |
| child_material_status | TEXT | 最终子件产出状态 |
| is_self_manufactured | TEXT | 是否自制（是/否） |

> 用途：展开产品的完整物料清单，结合采购单价计算材料成本。

---

## 表关系

```
purchase_order.inventory_code          ←→  bom_explosion.child_material_code   (通过物料编码关联采购单价)
bom_explosion.parent_material_code     ←→  routing.material_code               (同一产品的BOM和工艺)
stock_product_costs.inventory_code     ←→  inventory_detail_account_inbound_cost.inventory_code
stock_product_costs.production_order_number  ←→  inventory_detail_account_inbound_cost.production_order_number
```
