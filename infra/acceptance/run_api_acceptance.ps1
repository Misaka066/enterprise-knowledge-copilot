param(
    [string]$BaseUrl = "http://127.0.0.1:8000/api/v1",
    [string]$DocumentPath = (Join-Path $PSScriptRoot "demo-it-policy.md")
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

function Assert-True {
    param([bool]$Condition, [string]$Message)
    if (-not $Condition) {
        throw "ACCEPTANCE_ASSERTION_FAILED: $Message"
    }
}

function ConvertFrom-Sse {
    param([string]$Content)
    $events = @()
    foreach ($line in ($Content -split "`r?`n")) {
        if ($line.StartsWith("data: ")) {
            $events += ($line.Substring(6) | ConvertFrom-Json -Depth 30)
        }
    }
    return @($events)
}

function Invoke-Sse {
    param([string]$Path, [hashtable]$Body)
    $response = Invoke-WebRequest `
        -Uri "$BaseUrl$Path" `
        -Method Post `
        -Headers $script:Headers `
        -ContentType "application/json" `
        -Body ($Body | ConvertTo-Json -Depth 20 -Compress)
    Assert-True ($response.StatusCode -eq 200) "SSE endpoint $Path did not return HTTP 200"
    return @(ConvertFrom-Sse $response.Content)
}

$login = Invoke-RestMethod `
    -Uri "$BaseUrl/auth/login" `
    -Method Post `
    -ContentType "application/x-www-form-urlencoded" `
    -Body @{ username = "admin@example.com"; password = "admin-demo-2026" }
$Headers = @{ Authorization = "Bearer $($login.access_token)" }

$me = Invoke-RestMethod -Uri "$BaseUrl/auth/me" -Headers $Headers
Assert-True ($me.email -eq "admin@example.com") "demo admin login failed"

$suffix = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
$providerSecret = "sk-acceptance-$suffix-7319"
$providerConnection = Invoke-RestMethod `
    -Uri "$BaseUrl/provider-connections" `
    -Method Post `
    -Headers $Headers `
    -ContentType "application/json" `
    -Body (@{
        name = "验收连接-$suffix"
        kind = "openai_compatible"
        base_url = "https://provider.invalid/v1"
        capabilities = @("llm")
        api_key = $providerSecret
    } | ConvertTo-Json -Compress)
$providerJson = $providerConnection | ConvertTo-Json -Depth 10 -Compress
Assert-True (-not $providerJson.Contains($providerSecret)) "provider API echoed the plaintext credential"
Assert-True (-not $providerJson.Contains("credential_ciphertext")) "provider API exposed encrypted credential storage"
Assert-True ($providerConnection.api_key_configured) "provider credential was not marked configured"
Assert-True ($providerConnection.api_key_hint -eq "7319") "provider credential hint is incorrect"
$clearedProvider = Invoke-RestMethod `
    -Uri "$BaseUrl/provider-connections/$($providerConnection.id)/credentials" `
    -Method Delete `
    -Headers $Headers
Assert-True (-not $clearedProvider.api_key_configured) "provider credential was not cleared"
Invoke-RestMethod `
    -Uri "$BaseUrl/provider-connections/$($providerConnection.id)" `
    -Method Delete `
    -Headers $Headers

$connections = Invoke-RestMethod -Uri "$BaseUrl/provider-connections" -Headers $Headers
$deploymentLlm = $null
foreach ($connection in $connections) {
    if ($connection.credential_source -eq "environment" -and $connection.status -eq "ready" -and $connection.capabilities -contains "llm") {
        $deploymentLlm = $connection
        break
    }
}
Assert-True ($null -ne $deploymentLlm) "ready deployment LLM connection was not synchronized"
$deploymentModel = @($deploymentLlm.available_models)[0]
Assert-True (-not [string]::IsNullOrWhiteSpace($deploymentModel)) "deployment LLM connection has no model"

$workspace = Invoke-RestMethod `
    -Uri "$BaseUrl/workspaces" `
    -Method Post `
    -Headers $Headers `
    -ContentType "application/json" `
    -Body (@{ name = "真实验收-$suffix" } | ConvertTo-Json -Compress)

$policy = Invoke-RestMethod `
    -Uri "$BaseUrl/workspaces/$($workspace.id)/ai-policy" `
    -Method Put `
    -Headers $Headers `
    -ContentType "application/json" `
    -Body (@{
        daily_budget = 1.0
        soft_threshold_percent = 80
        hard_threshold_percent = 120
        primary_connection_id = $deploymentLlm.id
        primary_model = $deploymentModel
        fallback_connection_id = $deploymentLlm.id
        fallback_model = $deploymentModel
        max_prompt_tokens = 2048
    } | ConvertTo-Json -Compress)
Assert-True ($policy.max_prompt_tokens -eq 2048) "workspace AI policy was not persisted"
Assert-True ($policy.max_output_tokens -eq 4096) "new workspace output default is not 4096"
Assert-True ($policy.primary_connection_id -eq $deploymentLlm.id) "primary deployment connection was not persisted"
Assert-True ($policy.fallback_connection_id -eq $deploymentLlm.id) "fallback deployment connection was not persisted"

$kb = Invoke-RestMethod `
    -Uri "$BaseUrl/knowledge-bases" `
    -Method Post `
    -Headers $Headers `
    -ContentType "application/json" `
    -Body (@{
        workspace_id = $workspace.id
        name = "IT 服务台验收知识库"
        description = "隔离环境真实业务闭环验收"
    } | ConvertTo-Json -Compress)

$document = Invoke-RestMethod `
    -Uri "$BaseUrl/knowledge-bases/$($kb.id)/documents" `
    -Method Post `
    -Headers $Headers `
    -Form @{ file = Get-Item -LiteralPath $DocumentPath }

$deadline = [DateTime]::UtcNow.AddSeconds(90)
$job = $null
do {
    Start-Sleep -Milliseconds 500
    $jobs = @(Invoke-RestMethod -Uri "$BaseUrl/knowledge-bases/$($kb.id)/jobs" -Headers $Headers)
    $job = $jobs | Where-Object { $_.document_id -eq $document.id } | Select-Object -First 1
    if ($job -and $job.status -eq "failed") {
        throw "INGEST_FAILED: $($job.error)"
    }
} until (($job -and $job.status -eq "completed") -or [DateTime]::UtcNow -ge $deadline)
Assert-True ($null -ne $job -and $job.status -eq "completed") "document ingestion did not complete within 90 seconds"

$preview = Invoke-RestMethod -Uri "$BaseUrl/documents/$($document.id)/parse-preview" -Headers $Headers
Assert-True ($preview.chunk_count -gt 0) "ingested document has no chunks"

$retrievalCases = @(
    @{ query = "员工第一次使用 VPN 前需要做什么？"; marker = "首次使用企业 VPN 前必须完成多因素认证绑定" },
    @{ query = "VPN 无法连接时应该怎样排查？"; marker = "无法连接 VPN 时，应先确认网络连通性和多因素认证状态" },
    @{ query = "高优先级 VPN 故障多久首次响应？"; marker = "高优先级 VPN 故障的首次响应时间为 30 分钟" }
)
$evalQuestions = @()
foreach ($retrievalCase in $retrievalCases) {
    $matchingBlocks = @($preview.blocks | Where-Object { $_.snippet -like "*$($retrievalCase.marker)*" })
    Assert-True ($matchingBlocks.Count -eq 1) "parse-preview did not expose one unique target block for '$($retrievalCase.query)'"
    $targetBlock = $matchingBlocks[0]
    $evalQuestions += Invoke-RestMethod `
        -Uri "$BaseUrl/knowledge-bases/$($kb.id)/eval/questions" `
        -Method Post `
        -Headers $Headers `
        -ContentType "application/json" `
        -Body (@{
            question = $retrievalCase.query
            expected_chunk_ids = [string[]]@($targetBlock.chunk_id)
        } | ConvertTo-Json -Depth 10 -Compress)
}
$retrievalEval = Invoke-RestMethod `
    -Uri "$BaseUrl/knowledge-bases/$($kb.id)/eval/run" `
    -Method Post `
    -Headers $Headers `
    -ContentType "application/json" `
    -Body (@{ top_k = 2; run_generation = $false } | ConvertTo-Json -Compress)
Assert-True ($retrievalEval.detail.scored -eq 3) "retrieval Eval did not score all three questions"
Assert-True ([double]$retrievalEval.recall_at_k -eq 1.0) "retrieval Eval recall@2 was not 1.0"
Assert-True ([double]$retrievalEval.mrr -ge 0.8) "retrieval Eval MRR was below 0.8"

$memoryEvents = Invoke-Sse `
    -Path "/knowledge-bases/$($kb.id)/chat" `
    -Body @{ question = "以后请用中文回答。项目：VPN 接入治理" }
$memoryDone = $memoryEvents | Where-Object { $_.type -eq "done" } | Select-Object -Last 1
Assert-True ($null -ne $memoryDone) "memory capture chat stream has no done event"

$chatEvents = Invoke-Sse `
    -Path "/knowledge-bases/$($kb.id)/chat" `
    -Body @{ question = "高优先级 VPN 故障多久首次响应？" }
$chatDone = $chatEvents | Where-Object { $_.type -eq "done" } | Select-Object -Last 1
Assert-True ($null -ne $chatDone) "chat stream has no done event"
Assert-True (@($chatDone.citations).Count -gt 0) "chat answer has no citation"
Assert-True (($chatEvents | Where-Object { $_.type -eq "phase" -and $_.stage -eq "context_packed" }).Count -gt 0) "chat stream has no context budget event"

$memories = @(Invoke-RestMethod -Uri "$BaseUrl/memories?workspace_id=$($workspace.id)" -Headers $Headers)
$memoryRows = @($memories | ForEach-Object { $_ })
$activeMemories = @($memoryRows | Where-Object { $_.status -eq "active" })
Assert-True (($activeMemories | Where-Object { $_.scope -eq "global_private" }).Count -ge 1) "private preference memory was not extracted"
Assert-True (($activeMemories | Where-Object { $_.scope -eq "workspace_shared" }).Count -ge 1) "shared project memory was not extracted"

$agentEvents = Invoke-Sse `
    -Path "/knowledge-bases/$($kb.id)/agent-runs" `
    -Body @{ question = "创建工单：VPN 无法连接，影响验收用户接入。" }
$runStarted = $agentEvents | Where-Object { $_.type -eq "run_started" } | Select-Object -First 1
$approvalRequired = $agentEvents | Where-Object { $_.type -eq "approval_required" } | Select-Object -First 1
Assert-True ($null -ne $runStarted) "agent stream has no run_started event"
$agentEventSummary = @($agentEvents | ForEach-Object {
    if ($_.code) { "$($_.type):$($_.code)" } else { [string]$_.type }
}) -join ","
Assert-True ($null -ne $approvalRequired) "write tool did not enter approval state; events=$agentEventSummary"

$runBeforeApproval = Invoke-RestMethod -Uri "$BaseUrl/agent-runs/$($runStarted.run_id)" -Headers $Headers
Assert-True ($runBeforeApproval.status -eq "awaiting_approval") "agent run was not awaiting approval"

$approvalBody = @{ decision = "approved" } | ConvertTo-Json -Compress
$approvedRun = Invoke-RestMethod `
    -Uri "$BaseUrl/agent-runs/$($runStarted.run_id)/approvals/$($approvalRequired.approval.id)" `
    -Method Post `
    -Headers $Headers `
    -ContentType "application/json" `
    -Body $approvalBody
Assert-True ($approvedRun.status -eq "completed") "approved agent run did not complete"

$duplicateApproval = Invoke-RestMethod `
    -Uri "$BaseUrl/agent-runs/$($runStarted.run_id)/approvals/$($approvalRequired.approval.id)" `
    -Method Post `
    -Headers $Headers `
    -ContentType "application/json" `
    -Body $approvalBody
Assert-True ($duplicateApproval.status -eq "completed") "duplicate approval did not return the original completed run"

$ticket = $approvedRun.steps[0].result.ticket
Assert-True (-not [string]::IsNullOrWhiteSpace($ticket.key)) "created ticket has no stable key"
$ticketEvents = Invoke-Sse `
    -Path "/knowledge-bases/$($kb.id)/agent-runs" `
    -Body @{ question = "查询工单 $($ticket.key)" }
$ticketRunId = ($ticketEvents | Where-Object { $_.type -eq "run_started" } | Select-Object -First 1).run_id
$ticketRun = Invoke-RestMethod -Uri "$BaseUrl/agent-runs/$ticketRunId" -Headers $Headers
Assert-True ($ticketRun.status -eq "completed") "read-only ticket query did not complete"
Assert-True ($ticketRun.steps[0].tool_name -eq "get_ticket") "ticket query did not use get_ticket"

$costs = Invoke-RestMethod -Uri "$BaseUrl/workspaces/$($workspace.id)/costs" -Headers $Headers
$audits = @(Invoke-RestMethod -Uri "$BaseUrl/audit-logs?limit=200" -Headers $Headers)
$auditRows = @($audits | ForEach-Object { $_ })
Assert-True (($auditRows | Where-Object { $_.action -eq "agent.write_completed" }).Count -ge 1) "write action is missing from audit log"
foreach ($scope in @("global_private", "workspace_shared")) {
    Assert-True (($auditRows | Where-Object {
        $_.action -eq "memory.active" -and
        $_.resource_type -eq "memory" -and
        $_.metadata.source -eq "automatic" -and
        $_.metadata.scope -eq $scope
    }).Count -ge 1) "automatic active memory ($scope) is missing from audit log"
}

[ordered]@{
    result = "passed"
    provider_connection_lifecycle = "passed"
    workspace_id = $workspace.id
    knowledge_base_id = $kb.id
    document_id = $document.id
    ingest_job_status = $job.status
    chunk_count = $preview.chunk_count
    retrieval_eval_question_count = @($evalQuestions).Count
    retrieval_eval_scored = $retrievalEval.detail.scored
    retrieval_eval_recall_at_2 = $retrievalEval.recall_at_k
    retrieval_eval_mrr = $retrievalEval.mrr
    memory_capture_done = ($null -ne $memoryDone)
    chat_event_types = @($chatEvents | ForEach-Object { $_.type })
    chat_citation_count = @($chatDone.citations).Count
    active_memory_count = $activeMemories.Count
    memory_scopes = @($activeMemories | ForEach-Object { $_.scope } | Sort-Object -Unique)
    agent_run_id = $approvedRun.id
    agent_status_before_approval = $runBeforeApproval.status
    agent_status_after_approval = $approvedRun.status
    ticket_key = $ticket.key
    duplicate_approval_ticket_key = $duplicateApproval.steps[0].result.ticket.key
    ticket_query_status = $ticketRun.status
    cost_report_items = @($costs.items).Count
    audit_event_count = $auditRows.Count
} | ConvertTo-Json -Depth 20
