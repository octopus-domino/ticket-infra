import java.io.*;
import java.nio.charset.StandardCharsets;
import java.sql.*;
import java.util.Base64;

/** Private stdio bridge for the offline operator. No listeners or command-line credentials. */
class LifecycleJdbc {
  public static void main(String[] args) throws Exception {
    try (var db = DriverManager.getConnection(args[0], System.getenv("CODOC_LIFECYCLE_DB_USER"),
             System.getenv("CODOC_LIFECYCLE_DB_PASSWORD"));
         var input = new BufferedReader(new InputStreamReader(System.in, StandardCharsets.UTF_8))) {
      db.setSchema(args[1]);
      db.setAutoCommit(false);
      System.out.println("READY");
      String line;
      while ((line = input.readLine()) != null) {
        var fields = line.split("\t", -1);
        try {
          switch (fields[0]) {
            case "COMMIT" -> { db.commit(); System.out.println("OK 0"); }
            case "ROLLBACK" -> { db.rollback(); System.out.println("OK 0"); }
            default -> execute(db, fields);
          }
        } catch (SQLException failure) {
          // JDBC error messages can include SQL parameters or data.
          System.out.println("ERROR " + failure.getSQLState());
        }
      }
    } catch (SQLException failure) {
      System.out.println("ERROR " + failure.getSQLState());
      System.exit(2);
    }
  }

  private static void execute(Connection db, String[] fields) throws SQLException {
    try (var statement = db.prepareStatement(decode(fields[1]))) {
      for (int i = 2; i < fields.length; i++) statement.setString(i - 1, decode(fields[i]));
      if ("Q".equals(fields[0])) {
        try (var rows = statement.executeQuery()) {
          int columns = rows.getMetaData().getColumnCount();
          System.out.println("ROWS");
          while (rows.next()) {
            for (int i = 1; i <= columns; i++) {
              if (i > 1) System.out.print('\t');
              String value = rows.getString(i);
              System.out.print(value == null ? "-" : Base64.getEncoder().encodeToString(value.getBytes(StandardCharsets.UTF_8)));
            }
            System.out.println();
          }
          System.out.println("END");
        }
      } else {
        System.out.println("OK " + statement.executeUpdate());
      }
    }
    System.out.flush();
  }

  private static String decode(String encoded) {
    return new String(Base64.getDecoder().decode(encoded), StandardCharsets.UTF_8);
  }
}
