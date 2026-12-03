package com.fininsight.transaction.config;

import com.fininsight.transaction.service.SqlGuard;
import com.zaxxer.hikari.HikariDataSource;
import org.junit.jupiter.api.Test;

import javax.sql.DataSource;
import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Arrays;
import java.util.List;
import java.util.Locale;
import java.util.Set;
import java.util.TreeSet;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertInstanceOf;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertTrue;

public class AiDbConfigTest {

    static final Path SCRIPT = Path.of("..", "scripts", "create-ai-readonly-user.sh");

    /** scripts/create-ai-readonly-user.sh 里 TABLES="..." 的表名。 */
    public static Set<String> scriptTables() throws IOException {
        Matcher m = Pattern.compile("(?m)^TABLES=\"([^\"]*)\"").matcher(Files.readString(SCRIPT));
        assertTrue(m.find(), "TABLES= line");
        return new TreeSet<>(Arrays.asList(m.group(1).trim().split("\\s+")));
    }

    @Test
    void noPasswordMeansNoAiPool() {
        assertNull(AiDbConfig.aiDataSource("jdbc:mysql://localhost:3306/fininsight", "workmind_ai", ""));
        assertNull(AiDbConfig.aiDataSource("jdbc:mysql://localhost:3306/fininsight", "workmind_ai", null));
        assertNull(AiDbConfig.aiDataSource("jdbc:mysql://localhost:3306/fininsight", "workmind_ai", "   "));
    }

    @Test
    void passwordGivesLazyReadOnlyPool() {
        DataSource ds = AiDbConfig.aiDataSource("jdbc:mysql://127.0.0.1:1/none", "workmind_ai", "not-a-real-one");
        HikariDataSource h = assertInstanceOf(HikariDataSource.class, ds);
        try {
            assertTrue(h.isReadOnly());
            assertEquals("workmind_ai", h.getUsername());
            assertFalse(h.isRunning());  // nothing connected yet: a wrong account can't stop the backend from starting
        } finally {
            h.close();
        }
    }

    @Test
    void grantListMatchesGuardAndExcludesAuthTables() throws IOException {
        Set<String> tables = scriptTables();
        assertEquals(new TreeSet<>(SqlGuard.ALLOWED_TABLES), tables);
        for (String t : tables) {
            String l = t.toLowerCase(Locale.ROOT);
            for (String bad : List.of("user", "auth", "token", "password", "credential", "secret", "session")) {
                assertFalse(l.contains(bad), t);
            }
        }
    }

    @Test
    void scriptGrantsOnlySelect() throws IOException {
        String script = Files.readString(SCRIPT);
        Matcher m = Pattern.compile("(?m)^\\s*echo \"GRANT (.*)").matcher(script);
        int grants = 0;
        while (m.find()) {
            grants++;
            assertTrue(m.group(1).startsWith("SELECT ON "), m.group(1));
        }
        assertEquals(1, grants);
        assertTrue(script.contains("REVOKE ALL PRIVILEGES, GRANT OPTION FROM"));
        String upper = script.toUpperCase(Locale.ROOT);
        for (String bad : List.of("WITH GRANT OPTION", "GRANT ALL", "GRANT FILE", "GRANT PROCESS", "GRANT SUPER",
                                  "ON *.*", "AI_USER=\"ROOT\"")) {
            assertFalse(upper.contains(bad), bad);
        }
        assertTrue(script.contains("AI_USER=\"workmind_ai\""));
        assertTrue(script.contains("read -r -s"));  // passwords are never echoed
    }
}
