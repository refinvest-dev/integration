import java.io.OutputStream;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.StandardOpenOption;
import java.security.KeyStore;
import javax.crypto.spec.SecretKeySpec;

/**
 * Disposable integration only: wraps a synthetic raw key file into the PKCS12 form Core reads.
 * Arguments: key file, alias, output keystore. The password comes from REFINVEST_FIXTURE_WRAP_PASSWORD.
 */
public class RawFixtureKeystore {
    public static void main(String[] args) throws Exception {
        char[] password = System.getenv("REFINVEST_FIXTURE_WRAP_PASSWORD").toCharArray();
        KeyStore store = KeyStore.getInstance("PKCS12");
        store.load(null, null);
        store.setKeyEntry(args[1], new SecretKeySpec(Files.readAllBytes(Path.of(args[0])), "AES"), password, null);
        try (OutputStream output = Files.newOutputStream(Path.of(args[2]), StandardOpenOption.CREATE_NEW)) {
            store.store(output, password);
        }
    }
}
