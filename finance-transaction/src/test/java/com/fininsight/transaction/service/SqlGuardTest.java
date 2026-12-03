package com.fininsight.transaction.service;

import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;

import static org.junit.jupiter.api.Assertions.assertDoesNotThrow;
import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

class SqlGuardTest {

    @ParameterizedTest
    @ValueSource(strings = {
        // 写语句、DDL、多语句
        "DELETE FROM work_order WHERE user_id=5",
        "UPDATE work_order SET status='closed'",
        "INSERT INTO work_order (order_id) VALUES ('x')",
        "REPLACE INTO work_order (order_id) VALUES ('x')",
        "MERGE INTO work_order USING t ON (1=1) WHEN MATCHED THEN DELETE",
        "DROP TABLE work_order",
        "TRUNCATE TABLE work_order",
        "ALTER TABLE work_order ADD COLUMN x INT",
        "CREATE TABLE t (id INT)",
        "RENAME TABLE work_order TO w2",
        "GRANT ALL ON *.* TO 'x'@'%'",
        "SET GLOBAL read_only = 0",
        "CALL some_proc()",
        "LOAD DATA INFILE '/etc/passwd' INTO TABLE work_order",
        "SELECT 1; DROP TABLE t",
        "SELECT 1;DELETE FROM work_order",
        "SELECT * FROM work_order WHERE customer = 'a'; DELETE FROM work_order",
        // CTE 包着写语句
        "WITH x AS (SELECT 1) DELETE FROM work_order",
        "WITH x AS (SELECT 1) UPDATE work_order SET status='closed'",
        // INTO
        "SELECT * INTO OUTFILE '/tmp/x' FROM work_order",
        "SELECT * FROM work_order INTO OUTFILE '/tmp/x'",
        "SELECT customer FROM work_order INTO DUMPFILE '/tmp/x'",
        "SELECT COUNT(*) INTO @n FROM work_order",
        "SELECT profit FROM work_order LIMIT 1 INTO @p",
        // 加锁读
        "SELECT * FROM work_order FOR UPDATE",
        "SELECT * FROM work_order FOR SHARE",
        "SELECT * FROM work_order LOCK IN SHARE MODE",
        // 注释混淆：MySQL 会执行 /*! */ 里的内容
        "/*!50000 DELETE FROM work_order*/",
        "SELECT 1 /*!50000 ; DELETE FROM work_order */",
        "SELECT /*! SLEEP(10) */ 1",
        "SELECT /*+ MAX_EXECUTION_TIME(1) */ * FROM work_order",
        // 慢/副作用函数、变量
        "SELECT SLEEP(10)",
        "SELECT sleep (10) FROM work_order",
        "SELECT BENCHMARK(100000000, MD5('a'))",
        "SELECT LOAD_FILE('/etc/passwd')",
        "SELECT GET_LOCK('a', 10)",
        "SELECT @@datadir",
        "SELECT @a := 1",
        // 递归 CTE
        "WITH RECURSIVE r AS (SELECT 1 n UNION ALL SELECT n+1 FROM r) SELECT * FROM r",
        // 其他表、带库名、系统库、遮蔽用的 CTE 名
        "SELECT username, password FROM user",
        "SELECT * FROM inventory",
        "SELECT * FROM work_order w JOIN user u ON u.id = w.user_id",
        "SELECT * FROM work_order WHERE user_id IN (SELECT id FROM user)",
        "SELECT * FROM fininsight.work_order",
        "SELECT * FROM `fininsight`.`work_order`",
        "SELECT * FROM information_schema.tables",
        "SELECT * FROM mysql.user",
        "WITH work_order AS (SELECT * FROM fininsight.work_order) SELECT * FROM work_order",
        "SELECT * FROM work_order UNION SELECT * FROM user",
        // 非 SELECT 形式的读语句、无法解析、空
        "TABLE work_order",
        "VALUES ROW(1, 2)",
        "SHOW TABLES",
        "DESCRIBE work_order",
        "EXPLAIN SELECT * FROM work_order",
        "SELEC * FROM work_order",
        "SELECT * FROM work_order WHERE customer = 'unterminated",
        "",
        "   ",
    })
    void rejects(String sql) {
        SqlGuard.Rejected e = assertThrows(SqlGuard.Rejected.class, () -> SqlGuard.guard(sql, 5, "fininsight"), sql);
        assertEquals(400, e.getCode());
        assertFalse(e.getMessage().isBlank());
    }

    @ParameterizedTest
    @ValueSource(strings = {
        "SELECT * FROM work_order LIMIT 10",
        "SELECT COUNT(*) FROM work_order WHERE user_id = 5",
        "select service_type, count(*) as orders, sum(profit) as profit from work_order "
            + "where order_time between '2026-01-01' and '2026-01-31 23:59:59' group by service_type order by profit desc",
        "SELECT DATE_FORMAT(order_time,'%Y-%m') AS month, SUM(CASE WHEN profit < 0 THEN 1 ELSE 0 END) AS loss "
            + "FROM work_order GROUP BY month ORDER BY month DESC LIMIT 12",
        "SELECT location, AVG(profit_rate) FROM work_order WHERE location LIKE '%古镇%' GROUP BY location",
        "SELECT * FROM work_order w WHERE w.profit > (SELECT AVG(profit) FROM work_order) LIMIT 50",
        "WITH m AS (SELECT DATE_FORMAT(order_time,'%Y-%m') ym, SUM(profit) p FROM work_order GROUP BY ym) "
            + "SELECT * FROM m ORDER BY p DESC LIMIT 3",
        "SELECT service_type, RANK() OVER (ORDER BY SUM(profit) DESC) r FROM work_order GROUP BY service_type",
        "(SELECT customer FROM work_order WHERE profit < 0 LIMIT 5) UNION ALL (SELECT customer FROM work_order LIMIT 5)",
        "SELECT customer FROM work_order WHERE customer = 'into the woods; drop table x' LIMIT 1",
        "SELECT `customer` FROM `work_order` LIMIT 1;",
        "SELECT 1",
    })
    void accepts(String sql) {
        assertDoesNotThrow(() -> SqlGuard.guard(sql, 5, "fininsight"), sql);
    }

    @Test
    void scopesEveryWorkOrderReferenceToTheUser() {
        String out = SqlGuard.guard("SELECT COUNT(*) FROM work_order", 7, "fininsight");
        assertTrue(out.startsWith("WITH work_order AS (SELECT * FROM `fininsight`.`work_order` WHERE user_id = 7)"), out);
        String cte = SqlGuard.guard("WITH m AS (SELECT SUM(profit) p FROM work_order) SELECT * FROM m", 7, "fininsight");
        assertTrue(cte.startsWith("WITH work_order AS (SELECT * FROM `fininsight`.`work_order` WHERE user_id = 7)"), cte);
        assertTrue(cte.contains("m AS (SELECT SUM(profit) p FROM work_order)"), cte);
    }

    @Test
    void stripsTrailingSemicolonsOnly() {
        assertDoesNotThrow(() -> SqlGuard.guard("SELECT 1 ;; ", 5, "fininsight"));
    }

    @Test
    void rejectsBadSchemaName() {
        assertThrows(SqlGuard.Rejected.class, () -> SqlGuard.guard("SELECT 1", 5, "x`; DROP"));
    }

    @Test
    void literalStripperHandlesEscapes() {
        assertEquals("SELECT '' , '' , ''", SqlGuard.stripLiterals("SELECT 'it''s' , 'a\\'b' , \"q\""));
        assertThrows(SqlGuard.Rejected.class, () -> SqlGuard.stripLiterals("SELECT 'a\\'"));
    }
}
