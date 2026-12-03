package com.fininsight.transaction.service;

import com.fininsight.transaction.config.AiDbConfigTest;
import org.junit.jupiter.api.AfterAll;
import org.junit.jupiter.api.BeforeAll;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.TestInstance;
import org.springframework.dao.DataAccessException;
import org.springframework.jdbc.CannotGetJdbcConnectionException;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.jdbc.datasource.DriverManagerDataSource;
import org.springframework.jdbc.datasource.SingleConnectionDataSource;

import java.security.SecureRandom;
import java.util.HexFormat;
import java.util.List;
import java.util.Map;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;
import static org.junit.jupiter.api.Assumptions.assumeTrue;

/**
 * 对真实 MySQL 验证第 2、3 层和专用账号的授权。只在提供了 WM_IT_DB_URL / WM_IT_DB_USER / WM_IT_DB_PASSWORD
 * （管理员）时运行，否则跳过。
 * <p>
 * 不碰业务数据：写操作只针对本测试自己建、最后删除的探针表和探针函数；业务表只读。授权检查用随机名字、随机密码的一次性账号
 * （绝不是 workmind_ai），测完 DROP；随机密码不输出。
 */
@TestInstance(TestInstance.Lifecycle.PER_CLASS)
class ReadOnlySqlExecutorMySqlTest {

    private String url;
    private JdbcTemplate admin;
    private String probeTable;
    private String probeUser;
    private String probeFn;

    @BeforeAll
    void setUp() {
        url = System.getenv("WM_IT_DB_URL");
        String user = System.getenv("WM_IT_DB_USER");
        String pw = System.getenv("WM_IT_DB_PASSWORD");
        assumeTrue(url != null && user != null && pw != null, "WM_IT_DB_* not set: skipping real-MySQL checks");
        admin = new JdbcTemplate(new DriverManagerDataSource(url, user, pw));
        String suffix = HexFormat.of().formatHex(new SecureRandom().generateSeed(4));
        probeTable = "wm_guard_probe_" + suffix;
        probeUser = "wm_ai_probe_" + suffix;
        probeFn = "wm_guard_probe_fn_" + suffix;
        admin.execute("CREATE TABLE `" + probeTable + "` (id INT PRIMARY KEY)");
        admin.update("INSERT INTO `" + probeTable + "` VALUES (1)");
        admin.execute("CREATE FUNCTION `" + probeFn + "`() RETURNS INT MODIFIES SQL DATA DETERMINISTIC "
            + "BEGIN INSERT INTO `" + probeTable + "` VALUES (3); RETURN 1; END");
    }

    @AfterAll
    void tearDown() {
        if (admin == null) {
            return;
        }
        admin.execute("DROP FUNCTION IF EXISTS `" + probeFn + "`");
        admin.execute("DROP TABLE IF EXISTS `" + probeTable + "`");
        admin.execute("DROP USER IF EXISTS '" + probeUser + "'@'localhost'");
    }

    private int probeRows() {
        return admin.queryForObject("SELECT COUNT(*) FROM `" + probeTable + "`", Integer.class);
    }

    @Test
    void mysqlItselfRejectsWritesInsideTheReadOnlyTransaction() {
        ReadOnlySqlExecutor ex = new ReadOnlySqlExecutor(admin.getDataSource(), 10, 200);
        // 看起来是 SELECT、实际会写表的语句：驱动放行，只能靠 MySQL 的只读事务拒绝
        String sneaky = "SELECT `" + probeFn + "`() AS x";
        DataAccessException e = assertThrows(DataAccessException.class, () -> ex.queryReadOnly(sneaky));
        String msg = String.valueOf(e.getMostSpecificCause().getMessage());
        assertTrue(msg.contains("READ ONLY"), msg);  // ER_CANT_EXECUTE_IN_READ_ONLY_TRANSACTION
        // 对照：不在只读事务里时，同一条语句确实会写（证明上面的拒绝来自只读事务）
        admin.queryForObject(sneaky, Integer.class);
        assertEquals(2, probeRows());
        admin.update("DELETE FROM `" + probeTable + "` WHERE id = 3");
        // WITH ... DELETE / UPDATE：Connector/J 在 executeQuery 前就拒绝；第 1 层也拒绝
        for (String write : List.of(
                "WITH x AS (SELECT 1) DELETE FROM `" + probeTable + "`",
                "WITH x AS (SELECT 1) UPDATE `" + probeTable + "` SET id = 2")) {
            assertThrows(DataAccessException.class, () -> ex.queryReadOnly(write), write);
            assertThrows(SqlGuard.Rejected.class, () -> SqlGuard.validate(write));
        }
        assertEquals(1, probeRows());
    }

    @Test
    void connectionIsCleanAfterwards() {
        SingleConnectionDataSource one = new SingleConnectionDataSource(url, System.getenv("WM_IT_DB_USER"),
            System.getenv("WM_IT_DB_PASSWORD"), true);
        try {
            ReadOnlySqlExecutor ex = new ReadOnlySqlExecutor(one, 10, 200);
            assertEquals(1, ex.queryReadOnly("SELECT COUNT(*) AS n FROM `" + probeTable + "`").size());
            assertThrows(DataAccessException.class,
                () -> ex.queryReadOnly("WITH x AS (SELECT 1) DELETE FROM `" + probeTable + "`"));
            // 同一个物理连接上，普通写入照常（只读事务已 ROLLBACK，没有遗留只读状态）
            new JdbcTemplate(one).update("INSERT INTO `" + probeTable + "` VALUES (2)");
            new JdbcTemplate(one).update("DELETE FROM `" + probeTable + "` WHERE id = 2");
        } finally {
            one.destroy();
        }
        assertEquals(1, probeRows());
    }

    @Test
    void resultsAreScopedToTheUserAndRowCapped() {
        ReadOnlySqlExecutor ex = new ReadOnlySqlExecutor(admin.getDataSource(), 10, 200);
        List<Map<String, Object>> perUser = ex.run(2, "SELECT user_id, COUNT(*) AS n FROM work_order GROUP BY user_id");
        assertTrue(perUser.size() <= 1, perUser.toString());
        perUser.forEach(r -> assertEquals(2L, ((Number) r.get("user_id")).longValue()));
        // 即使 SQL 写了别的 user_id，也只能看到当前用户的数据
        List<Map<String, Object>> other = ex.run(2, "SELECT COUNT(*) AS n FROM work_order WHERE user_id = 5");
        assertEquals(0L, ((Number) other.get(0).get("n")).longValue());
        assertEquals(200, ex.run(5, "SELECT order_id FROM work_order").size());
    }

    @Test
    void queryTimeoutIsEnforced() {
        ReadOnlySqlExecutor ex = new ReadOnlySqlExecutor(admin.getDataSource(), 1, 200);
        long t0 = System.nanoTime();
        assertThrows(DataAccessException.class, () -> ex.queryReadOnly("SELECT SLEEP(5)"));
        assertTrue((System.nanoTime() - t0) / 1_000_000 < 4_000, "timed out in time");
    }

    @Test
    void dedicatedAccountWithScriptGrantsCanOnlyReadAllowedTables() throws Exception {
        String pw = HexFormat.of().formatHex(new SecureRandom().generateSeed(16));  // never printed
        admin.execute("CREATE USER '" + probeUser + "'@'localhost' IDENTIFIED BY '" + pw + "'");
        String schema = admin.queryForObject("SELECT DATABASE()", String.class);
        for (String t : AiDbConfigTest.scriptTables()) {  // exactly the script's grant list
            admin.execute("GRANT SELECT ON `" + schema + "`.`" + t + "` TO '" + probeUser + "'@'localhost'");
        }
        JdbcTemplate ai = new JdbcTemplate(new DriverManagerDataSource(url, probeUser, pw));
        assertTrue(ai.queryForObject("SELECT COUNT(*) FROM work_order WHERE user_id = 2", Long.class) >= 0);
        for (String denied : List.of(
                "SELECT COUNT(*) FROM `user`",
                "SELECT COUNT(*) FROM inventory",
                "SELECT COUNT(*) FROM `" + probeTable + "`",
                "SELECT COUNT(*) FROM mysql.user")) {
            assertThrows(DataAccessException.class, () -> ai.queryForObject(denied, Long.class), denied);
        }
        assertThrows(DataAccessException.class,
            () -> ai.update("UPDATE work_order SET status = status WHERE order_id = 'no-such-order'"));
        assertThrows(DataAccessException.class, () -> ai.update("DELETE FROM work_order WHERE order_id = 'no-such-order'"));
        assertThrows(DataAccessException.class, () -> ai.execute("CREATE TABLE wm_should_not_exist (id INT)"));

        ReadOnlySqlExecutor ex = new ReadOnlySqlExecutor(new DriverManagerDataSource(url, probeUser, pw), 10, 200);
        assertEquals(1, ex.run(2, "SELECT COUNT(*) AS n FROM work_order").size());
        // 第 3 层在专用账号上同样生效
        assertThrows(DataAccessException.class,
            () -> ex.queryReadOnly("WITH x AS (SELECT 1) DELETE FROM work_order WHERE order_id = 'no-such-order'"));
        // 账号配了但密码错：连接错误，不会退回别的账号
        ReadOnlySqlExecutor wrong = new ReadOnlySqlExecutor(new DriverManagerDataSource(url, probeUser, pw + "x"), 10, 200);
        assertThrows(CannotGetJdbcConnectionException.class, () -> wrong.run(2, "SELECT COUNT(*) FROM work_order"));
    }
}
