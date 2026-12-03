package com.fininsight.transaction.service;

import com.fininsight.transaction.config.AiDbConfig;
import org.junit.jupiter.api.Test;
import org.springframework.jdbc.CannotGetJdbcConnectionException;
import org.springframework.jdbc.core.JdbcTemplate;

import javax.sql.DataSource;
import java.io.PrintWriter;
import java.lang.reflect.Field;
import java.sql.Connection;
import java.sql.SQLException;
import java.sql.SQLFeatureNotSupportedException;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.logging.Logger;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

/** 没有数据库：用会记录调用次数的假数据源，确认没有只读账号时拒绝执行、有时只用它、并且先做语句检查。 */
class ReadOnlySqlExecutorTest {

    /** 每次取连接都计数并失败，所以能看出执行器用的是哪个数据源。 */
    static final class CountingDataSource implements DataSource {
        final AtomicInteger calls = new AtomicInteger();

        @Override
        public Connection getConnection() throws SQLException {
            calls.incrementAndGet();
            throw new SQLException("fake datasource");
        }

        @Override
        public Connection getConnection(String u, String p) throws SQLException {
            return getConnection();
        }

        @Override
        public PrintWriter getLogWriter() {
            return null;
        }

        @Override
        public void setLogWriter(PrintWriter out) {
        }

        @Override
        public void setLoginTimeout(int seconds) {
        }

        @Override
        public int getLoginTimeout() {
            return 0;
        }

        @Override
        public Logger getParentLogger() throws SQLFeatureNotSupportedException {
            throw new SQLFeatureNotSupportedException();
        }

        @Override
        public <T> T unwrap(Class<T> iface) throws SQLException {
            throw new SQLException("no");
        }

        @Override
        public boolean isWrapperFor(Class<?> iface) {
            return false;
        }
    }

    @Test
    void refusesWithoutAiAccountAndHoldsNoOtherDataSource() throws Exception {
        ReadOnlySqlExecutor ex = new ReadOnlySqlExecutor(null, 10, 200);
        assertFalse(ex.isEnabled());
        ReadOnlySqlExecutor.Disabled e = assertThrows(ReadOnlySqlExecutor.Disabled.class, () -> ex.run(5, "SELECT 1"));
        assertEquals(503, e.getCode());
        assertTrue(e.getMessage().contains("create-ai-readonly-user.sh"), e.getMessage());
        assertThrows(ReadOnlySqlExecutor.Disabled.class, () -> ex.queryReadOnly("SELECT 1"));
        // 停用时不持有任何数据源/JdbcTemplate，所以不可能退回主数据源（root）
        for (Field f : ReadOnlySqlExecutor.class.getDeclaredFields()) {
            if (DataSource.class.isAssignableFrom(f.getType()) || JdbcTemplate.class.isAssignableFrom(f.getType())) {
                f.setAccessible(true);
                assertNull(f.get(ex), f.getName());
            }
        }
    }

    @Test
    void configFailsClosedWithoutPassword() {
        ReadOnlySqlExecutor ex = new AiDbConfig().aiSqlExecutor("jdbc:mysql://localhost:3306/fininsight", "workmind_ai", "",
            10, 200);
        assertFalse(ex.isEnabled());
        assertThrows(ReadOnlySqlExecutor.Disabled.class, () -> ex.run(5, "SELECT 1"));
    }

    @Test
    void usesOnlyAiDataSourceWhenConfigured() {
        CountingDataSource ai = new CountingDataSource();
        ReadOnlySqlExecutor ex = new ReadOnlySqlExecutor(ai, 10, 200);
        assertTrue(ex.isEnabled());
        // 账号配了但连不上：报连接错误，不是"停用"，也没有别的数据源可退
        assertThrows(CannotGetJdbcConnectionException.class, () -> ex.queryReadOnly("SELECT 1"));
        assertThrows(CannotGetJdbcConnectionException.class, () -> ex.run(5, "SELECT 1"));  // schema lookup, same pool
        assertEquals(2, ai.calls.get());
    }

    @Test
    void guardRunsBeforeAnyConnection() {
        CountingDataSource ai = new CountingDataSource();
        ReadOnlySqlExecutor ex = new ReadOnlySqlExecutor(ai, 10, 200) {
            @Override
            String schema() {
                return "fininsight";
            }
        };
        assertThrows(SqlGuard.Rejected.class, () -> ex.run(5, "WITH x AS (SELECT 1) DELETE FROM work_order"));
        assertEquals(0, ai.calls.get());
    }
}
