# 原生工具合同集 `resume_native_contracts_v1`

该数据集把冻结的 `resume_it_ops_v1/contract_cases.json` 的 20 个 `case_id` 映射到当前产品真实的 KB 授权、审批和外部写状态机。它不修改原数据集，也不把字段改名或不支持的权限语义算作通过。

运行 `python3 backend/evals/resume_native_contracts_v1/validate.py` 可验证 20 条映射、结论类型和数据文件 SHA-256。`executable` 仍须由其引用的应用测试证实；`adapted`、`not_applicable` 与 `pending_verification` 都不计为原合同通过。
