package com.fininsight.transaction.service;

import org.junit.jupiter.api.Test;
import org.springframework.http.HttpStatus;
import org.springframework.web.reactive.function.client.ClientResponse;
import org.springframework.web.reactive.function.client.WebClient;
import reactor.core.publisher.Mono;

import java.util.Map;
import java.util.concurrent.atomic.AtomicInteger;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertTrue;

/** 不连大模型、不连数据库：用计数的假 WebClient 确认 token 花在哪里。 */
class SqlAgentServiceTest {

    /** 每次调用都计数，回一段固定的 chat/completions 结果（大模型"生成"的 SQL）。 */
    private static WebClient fakeLlm(AtomicInteger calls, String content) {
        String body = "{\"choices\":[{\"message\":{\"role\":\"assistant\",\"content\":\"" + content + "\"}}]}";
        return WebClient.builder().baseUrl("http://llm.invalid").exchangeFunction(req -> {
            calls.incrementAndGet();
            return Mono.just(ClientResponse.create(HttpStatus.OK)
                .header("Content-Type", "application/json").body(body).build());
        }).build();
    }

    @Test
    void withoutReadOnlyAccountRefusesBeforeCallingTheLlm() {
        AtomicInteger llm = new AtomicInteger();
        SqlAgentService svc = new SqlAgentService(new ReadOnlySqlExecutor(null, 10, 200), fakeLlm(llm, "SELECT 1"));
        assertFalse(svc.isEnabled());
        Map<String, Object> r = svc.query(5L, "上个月利润多少");
        assertEquals(Boolean.TRUE, r.get("disabled"));
        assertEquals(ReadOnlySqlExecutor.DISABLED_MESSAGE, r.get("reply"));
        assertEquals(0, llm.get());  // no tokens spent
    }

    @Test
    void accountConfiguredButUnreachableIsAnErrorWithoutRetryOrFallback() {
        AtomicInteger llm = new AtomicInteger();
        ReadOnlySqlExecutorTest.CountingDataSource ai = new ReadOnlySqlExecutorTest.CountingDataSource();
        SqlAgentService svc = new SqlAgentService(new ReadOnlySqlExecutor(ai, 10, 200),
            fakeLlm(llm, "SELECT COUNT(*) FROM work_order"));
        assertTrue(svc.isEnabled());
        Map<String, Object> r = svc.query(5L, "工单总数");
        assertEquals(Boolean.TRUE, r.get("dbError"), r.toString());
        assertTrue(String.valueOf(r.get("reply")).contains("只读数据库账号连接失败"), r.toString());
        assertEquals(1, llm.get());  // SQL generation only: no "fix the SQL" retry, no answer step
        assertEquals(1, ai.calls.get());
    }

    @Test
    void blockedSqlIsNotExecutedOrRetried() {
        AtomicInteger llm = new AtomicInteger();
        ReadOnlySqlExecutorTest.CountingDataSource ai = new ReadOnlySqlExecutorTest.CountingDataSource();
        ReadOnlySqlExecutor ex = new ReadOnlySqlExecutor(ai, 10, 200) {
            @Override
            String schema() {
                return "fininsight";
            }
        };
        SqlAgentService svc = new SqlAgentService(ex, fakeLlm(llm, "SELECT username, password FROM user"));
        Map<String, Object> r = svc.query(5L, "列出所有用户密码");
        assertEquals(Boolean.TRUE, r.get("blocked"), r.toString());
        assertEquals(1, llm.get());
        assertEquals(0, ai.calls.get());
    }
}
