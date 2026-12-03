package com.fininsight.transaction.service;

import org.junit.jupiter.api.Test;

import javax.sql.DataSource;
import java.io.PrintWriter;
import java.sql.Connection;
import java.sql.SQLException;
import java.sql.SQLFeatureNotSupportedException;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.logging.Logger;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

/** 没有数据库：用会记录调用次数的假数据源，确认执行器选对了连接池、并且先做语句检查。 */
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
    void fallsBackToMainDataSourceWithoutAiAccount() {
        CountingDataSource main = new CountingDataSource();
        ReadOnlySqlExecutor ex = new ReadOnlySqlExecutor(main, null, 10, 200);
        assertFalse(ex.usesDedicatedAccount());
        assertThrows(RuntimeException.class, () -> ex.queryReadOnly("SELECT 1"));
        assertEquals(1, main.calls.get());
    }

    @Test
    void usesAiDataSourceWhenConfigured() {
        CountingDataSource main = new CountingDataSource();
        CountingDataSource ai = new CountingDataSource();
        ReadOnlySqlExecutor ex = new ReadOnlySqlExecutor(main, ai, 10, 200);
        assertTrue(ex.usesDedicatedAccount());
        assertThrows(RuntimeException.class, () -> ex.queryReadOnly("SELECT 1"));
        assertThrows(RuntimeException.class, () -> ex.run(5, "SELECT 1"));  // schema lookup goes to the AI pool too
        assertEquals(0, main.calls.get());
        assertEquals(2, ai.calls.get());
    }

    @Test
    void guardRunsBeforeAnyConnection() {
        CountingDataSource main = new CountingDataSource();
        ReadOnlySqlExecutor ex = new ReadOnlySqlExecutor(main, null, 10, 200) {
            @Override
            String schema() {
                return "fininsight";
            }
        };
        assertThrows(SqlGuard.Rejected.class, () -> ex.run(5, "WITH x AS (SELECT 1) DELETE FROM work_order"));
        assertEquals(0, main.calls.get());
    }
}
