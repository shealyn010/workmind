package com.fininsight.transaction.config;

import com.fininsight.transaction.service.ReadOnlySqlExecutor;
import com.zaxxer.hikari.HikariDataSource;
import lombok.extern.slf4j.Slf4j;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;

import javax.sql.DataSource;

/**
 * AI 生成 SQL 的执行器。可选的专用只读账号（scripts/create-ai-readonly-user.sh 创建）：
 * 密码为空时不建连接池，退回主数据源 + 只读事务；后端照常启动，AI 仍是可选功能。
 */
@Slf4j
@Configuration
public class AiDbConfig {

    @Bean
    public ReadOnlySqlExecutor aiSqlExecutor(DataSource dataSource,
                                             @Value("${spring.datasource.url}") String url,
                                             @Value("${fininsight.ai.db.username:workmind_ai}") String username,
                                             @Value("${fininsight.ai.db.password:}") String password,
                                             @Value("${fininsight.ai.db.query-timeout-seconds:10}") int timeoutSeconds,
                                             @Value("${fininsight.ai.db.max-rows:200}") int maxRows) {
        return new ReadOnlySqlExecutor(dataSource, aiDataSource(url, username, password), timeoutSeconds, maxRows);
    }

    /** 只读账号的连接池；没配密码时返回 null。连接池懒加载，账号不存在或密码错也不影响启动。 */
    static DataSource aiDataSource(String url, String username, String password) {
        if (password == null || password.isBlank()) {
            log.info("[AI-SQL] 未配置 WORKMIND_AI_DB_PASSWORD，AI 生成的 SQL 走主数据源 + 只读事务；"
                + "可运行 scripts/create-ai-readonly-user.sh 创建专用只读账号");
            return null;
        }
        HikariDataSource ds = new HikariDataSource();  // 无参构造：第一次取连接时才建池
        ds.setPoolName("ai-readonly");
        ds.setJdbcUrl(url);
        ds.setUsername(username);
        ds.setPassword(password);
        ds.setReadOnly(true);
        ds.setMaximumPoolSize(3);
        ds.setMinimumIdle(0);
        log.info("[AI-SQL] AI 生成的 SQL 使用专用只读账号 {}", username);
        return ds;
    }
}
