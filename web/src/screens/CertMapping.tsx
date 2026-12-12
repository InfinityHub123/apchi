import type { S } from "../api/client";
import {
  useCertificateMapping,
  useDeleteCertificateMapping,
  usePutCertificateMapping,
} from "../api/queries";
import { DocumentScreen } from "./Document";

const EXAMPLE: S["CertificateMapping"] = {
  rules: [{ pattern: "CN=([^,]+),OU=analytics.*", case: "lower" }],
};

/** How the subject of a certificate a client signs in with becomes a Trino user. */
export function CertMappingScreen() {
  return (
    <DocumentScreen
      title="Certificate mapping"
      sub="How a client certificate's subject becomes a Trino user, when clients sign in by certificate. First match wins; a subject no rule matches is refused."
      path="certificate-mapping/user-mapping.json"
      example={EXAMPLE}
      read={useCertificateMapping()}
      put={usePutCertificateMapping()}
      remove={useDeleteCertificateMapping()}
    />
  );
}
