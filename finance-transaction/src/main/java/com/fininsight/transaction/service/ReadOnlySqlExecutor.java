package com.fininsight.transaction.service;

import com.fininsight.common.exception.BizException;
import lombok.extern.slf4j.Slf4j;
import org.springframework.jdbc.core.ColumnMapRowMapper;
import org.springframework.jdbc.core.ConnectionCallback;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.jdbc.core.RowMapperResultSetExtractor;

import javax.sql.DataSource;
import java.sql.ResultSet;
import java.sql.Statement;
import java.util.List;
import java.util.Map;

/**
 * 执行 AI 生成的 SQL（第 2、3 层：数据库级只读 + 资源上限），只用专用只读账号。
 * <ul>
 *   <li>只读账号（fininsight.ai.db.password）没配置时，执行器处于停用状态：任何查询都抛 {@link Disabled}，
 *       绝不退回主数据源（root）——它根本不持有主数据源。</li>
 *   <li>账号配置了但连不上（密码错、账号不存在、MySQL 没开）时照样报错，同样不退回。</li>
 *   <li>每条查询在 {@code START TRANSACTION READ ONLY} 里执行、最后 ROLLBACK：MySQL 自己拒绝任何写表语句。</li>
 *   <li>查询超时（默认 10 秒，驱动超时后 KILL QUERY）、最多返回行数（默认 200，驱动用 SQL_SELECT_LIMIT 在服务端截断）。</li>
 * </ul>
 * 进来的 SQL 必须先经过 {@link SqlGuard#guard}；{@link #run} 会做这一步。
 */
@Slf4j
public class ReadOnlySqlExecutor {

    public static final String DISABLED_MESSAGE =
        "AI 查询已停用：还没有配置只读数据库账号，请先运行 scripts/create-ai-readonly-user.sh";

    /** 没有配置只读账号：AI 生成 SQL 的查询整体停用。 */
    public static final class Disabled extends BizException {
        public Disabled() {
            super(503, DISABLED_MESSAGE);
        }
    }

    private final DataSource aiDataSource;
    private final JdbcTemplate jdbc;
    private final int timeoutSeconds;
    private final int maxRows;
    private volatile String schema;

    /**
     * @param aiDataSource 只读账号的数据源；null 表示没配置，此时执行器停用
     */
    public ReadOnlySqlExecutor(DataSource aiDataSource, int timeoutSeconds, int maxRows) {
        this.aiDataSource = aiDataSource;
        this.jdbc = aiDataSource != null ? new JdbcTemplate(aiDataSource) : null;
        this.timeoutSeconds = timeoutSeconds;
        this.maxRows = maxRows;
    }

    /** 是否已配置只读账号（没配置时 AI 生成 SQL 的查询停用）。 */
    public boolean isEnabled() {
        return jdbc != null;
    }

    public int maxRows() {
        return maxRows;
    }

    /** 检查、限定到 userId、再只读执行。不合格的 SQL 抛 {@link SqlGuard.Rejected}。 */
    public List<Map<String, Object>> run(long userId, String llmSql) {
        requireEnabled();
        String sql = SqlGuard.guard(llmSql, userId, schema());
        return queryReadOnly(sql);
    }

    /** 只读事务里执行一条查询（不做语句检查，调用方负责先过 SqlGuard）。 */
    public List<Map<String, Object>> queryReadOnly(String sql) {
        requireEnabled();
        return jdbc.execute((ConnectionCallback<List<Map<String, Object>>>) con -> {
            try (Statement begin = con.createStatement()) {
                begin.execute("START TRANSACTION READ ONLY");
            }
            try (Statement st = con.createStatement()) {
                st.setQueryTimeout(timeoutSeconds);
                st.setMaxRows(maxRows);
                try (ResultSet rs = st.executeQuery(sql)) {
                    return new RowMapperResultSetExtractor<>(new ColumnMapRowMapper()).extractData(rs);
                }
            } finally {
                try (Statement end = con.createStatement()) {
                    end.execute("ROLLBACK");
                }
            }
        });
    }

    private void requireEnabled() {
        if (jdbc == null) {
            throw new Disabled();
        }
    }

    /** 关闭只读账号的连接池（Spring 关闭时按 @Bean 的 close 推断调用）。 */
    public void close() {
        if (aiDataSource instanceof AutoCloseable c) {
            try {
                c.close();
            } catch (Exception e) {
                log.debug("[AI-SQL] 关闭只读连接池: {}", e.getMessage());
            }
        }
    }

    String schema() {
        String s = schema;
        if (s == null) {
            s = jdbc.queryForObject("SELECT DATABASE()", String.class);
            schema = s;
        }
        return s;
    }
}
