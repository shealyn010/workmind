package com.fininsight.transaction.service;

import com.fininsight.common.exception.BizException;
import net.sf.jsqlparser.parser.CCJSqlParserUtil;
import net.sf.jsqlparser.statement.Statement;
import net.sf.jsqlparser.statement.Statements;
import net.sf.jsqlparser.statement.select.ParenthesedSelect;
import net.sf.jsqlparser.statement.select.PlainSelect;
import net.sf.jsqlparser.statement.select.Select;
import net.sf.jsqlparser.statement.select.SetOperationList;
import net.sf.jsqlparser.statement.select.WithItem;
import net.sf.jsqlparser.util.TablesNamesFinder;

import java.util.ArrayList;
import java.util.HashSet;
import java.util.List;
import java.util.Locale;
import java.util.Set;
import java.util.regex.Pattern;

/**
 * AI 生成 SQL 的安全检查（第 1 层：语句级）。
 * <p>
 * 只放行一条普通 SELECT（允许非递归 CTE），只能读 {@link #ALLOWED_TABLES}，并把结果限定在当前用户：
 * 在最前面加一个与表同名的 CTE {@code WITH work_order AS (SELECT * FROM schema.work_order WHERE user_id = ?)}，
 * 语句里所有未限定库名的 work_order 引用都会落到这个 CTE 上；带库名的表引用一律拒绝，所以绕不过去。
 * 任何解析失败都拒绝（fail closed）。第 2、3 层（只读事务/只读账号、超时、行数上限）见 {@link ReadOnlySqlExecutor}。
 */
public final class SqlGuard {

    /** AI 可以读的表。scripts/create-ai-readonly-user.sh 的 GRANT 列表必须与它一致（有测试校验）。 */
    public static final Set<String> ALLOWED_TABLES = Set.of("work_order");

    static final int MAX_SQL_LENGTH = 5000;

    /** 被拦截的 SQL；BizException(400)，消息给人看。 */
    public static final class Rejected extends BizException {
        public Rejected(String msg) {
            super(400, msg);
        }
    }

    private record Rule(Pattern pattern, String message) {
    }

    /** 在去掉字符串字面量后的大写文本里查找（字面量里的内容不算）。 */
    private static final List<Rule> FORBIDDEN = List.of(
        new Rule(Pattern.compile("\\bINTO\\b"), "不允许 SELECT ... INTO（写文件或变量）"),
        new Rule(Pattern.compile("\\bFOR\\s+(UPDATE|SHARE)\\b"), "不允许加锁读（FOR UPDATE / FOR SHARE）"),
        new Rule(Pattern.compile("\\bLOCK\\s+IN\\s+SHARE\\s+MODE\\b"), "不允许加锁读（LOCK IN SHARE MODE）"),
        new Rule(Pattern.compile("\\bRECURSIVE\\b"), "不允许递归 CTE"),
        new Rule(Pattern.compile("\\b(SLEEP|BENCHMARK|LOAD_FILE|GET_LOCK|RELEASE_LOCK|RELEASE_ALL_LOCKS|IS_FREE_LOCK"
            + "|IS_USED_LOCK|SOURCE_POS_WAIT|MASTER_POS_WAIT|WAIT_FOR_EXECUTED_GTID_SET"
            + "|WAIT_UNTIL_SQL_THREAD_AFTER_GTIDS)\\s*\\("),
            "不允许调用 SLEEP / BENCHMARK / LOAD_FILE / 锁函数等有副作用或拖慢数据库的函数"),
        new Rule(Pattern.compile("@"), "不允许使用变量（@ / @@）"),
        new Rule(Pattern.compile(":="), "不允许变量赋值（:=）"),
        new Rule(Pattern.compile(";"), "只允许一条语句"));

    private SqlGuard() {
    }

    /**
     * 检查 AI 生成的 SQL，返回真正要执行的、已限定到 userId 的 SQL；不合格时抛 {@link Rejected}。
     *
     * @param schema 业务库名（work_order 所在的库），用于 CTE 里引用真实表
     */
    public static String guard(String sql, long userId, String schema) {
        Select select = validate(sql);
        if (schema == null || !schema.matches("[A-Za-z0-9_]{1,64}")) {
            throw new Rejected("无法确定业务库名，已拒绝执行");
        }
        WithItem scope = scopeCte(userId, schema);
        List<WithItem> items = new ArrayList<>();
        items.add(scope);
        if (select.getWithItemsList() != null) {
            items.addAll(select.getWithItemsList());
        }
        select.setWithItemsList(items);
        return select.toString();
    }

    /** 第 1 层检查本身（不做用户限定），返回解析好的 SELECT。 */
    public static Select validate(String sql) {
        if (sql == null || sql.isBlank()) {
            throw new Rejected("SQL 为空");
        }
        String s = sql.strip();
        while (s.endsWith(";")) {
            s = s.substring(0, s.length() - 1).strip();
        }
        if (s.length() > MAX_SQL_LENGTH) {
            throw new Rejected("SQL 太长（超过 " + MAX_SQL_LENGTH + " 字符）");
        }
        // MySQL 会执行 /*! ... */ 里的内容（解析器把它当注释），优化器提示 /*+ */ 也不放行；在原文上查，宁可误杀
        if (s.contains("/*!") || s.contains("/*+")) {
            throw new Rejected("不允许 MySQL 可执行注释（/*! */）或优化器提示（/*+ */）");
        }
        String bare = stripLiterals(s).toUpperCase(Locale.ROOT);
        for (Rule r : FORBIDDEN) {
            if (r.pattern().matcher(bare).find()) {
                throw new Rejected(r.message());
            }
        }

        Statements parsed;
        try {
            parsed = CCJSqlParserUtil.parseStatements(s);
        } catch (Exception | Error e) {  // JSQLParserException, 以及解析器内部的 TokenMgrError 等
            throw new Rejected("SQL 无法解析，已拒绝执行");
        }
        if (parsed == null || parsed.size() != 1) {
            throw new Rejected("只允许一条语句");
        }
        Statement st = parsed.get(0);
        if (!(st instanceof PlainSelect || st instanceof SetOperationList || st instanceof ParenthesedSelect)) {
            throw new Rejected("只允许 SELECT 查询，不允许 " + kind(st));
        }
        Select select = (Select) st;

        Set<String> cteNames = new HashSet<>();
        if (select.getWithItemsList() != null) {
            for (WithItem w : select.getWithItemsList()) {
                if (w.isRecursive()) {
                    throw new Rejected("不允许递归 CTE");
                }
                String n = w.getAlias() != null ? norm(w.getAlias().getName()) : "";
                if (ALLOWED_TABLES.contains(n)) {
                    throw new Rejected("不允许定义名为 " + n + " 的 CTE");
                }
                cteNames.add(n);
            }
        }
        Set<String> tables;
        try {
            tables = new TablesNamesFinder().getTables((Statement) select);
        } catch (Exception | Error e) {
            throw new Rejected("无法确定 SQL 访问了哪些表，已拒绝执行");
        }
        for (String t : tables) {
            if (t.contains(".")) {
                throw new Rejected("不允许带库名的表引用：" + t);
            }
            String n = norm(t);
            if (!ALLOWED_TABLES.contains(n) && !cteNames.contains(n)) {
                throw new Rejected("只允许查询 " + String.join("、", ALLOWED_TABLES) + "，不允许访问 " + t);
            }
        }
        return select;
    }

    private static WithItem scopeCte(long userId, String schema) {
        try {
            Select tmpl = (Select) CCJSqlParserUtil.parse(
                "WITH work_order AS (SELECT * FROM `" + schema + "`.`work_order` WHERE user_id = " + userId + ") "
                    + "SELECT 1");
            return tmpl.getWithItemsList().get(0);
        } catch (Exception e) {
            throw new IllegalStateException("scope CTE", e);
        }
    }

    private static String norm(String name) {
        return name.replace("`", "").replace("\"", "").toLowerCase(Locale.ROOT).strip();
    }

    private static String kind(Statement st) {
        String n = st.getClass().getSimpleName();
        return n.isEmpty() ? "该语句" : n;
    }

    /** 去掉 '…'、"…" 字面量（支持 '' 和反斜杠转义）；字面量没闭合则拒绝。反引号标识符保留。 */
    static String stripLiterals(String s) {
        StringBuilder out = new StringBuilder(s.length());
        int i = 0;
        while (i < s.length()) {
            char c = s.charAt(i);
            if (c == '\'' || c == '"') {
                int j = i + 1;
                boolean closed = false;
                while (j < s.length()) {
                    char d = s.charAt(j);
                    if (d == '\\') {
                        j += 2;
                        continue;
                    }
                    if (d == c) {
                        if (j + 1 < s.length() && s.charAt(j + 1) == c) {
                            j += 2;
                            continue;
                        }
                        closed = true;
                        break;
                    }
                    j++;
                }
                if (!closed) {
                    throw new Rejected("SQL 里有未闭合的字符串");
                }
                out.append("''");
                i = j + 1;
            } else {
                out.append(c);
                i++;
            }
        }
        return out.toString();
    }

    /** 仅供日志：把 SQL 压成一行并截断。 */
    public static String brief(String sql) {
        String one = sql == null ? "" : sql.replaceAll("\\s+", " ").strip();
        return one.length() > 200 ? one.substring(0, 200) + "…" : one;
    }
}
