import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, done, putForm, unwrap, type S } from "./client";

/**
 * Every read and write the console makes, one hook each.
 *
 * Any edit changes the Candidate, so every write refreshes everything: the Review, the Section
 * it touched, and the screens that show the change count. Cheaper than tracking which read a
 * write could affect, and never wrong.
 */
function useEdit<A = void, R = unknown>(write: (args: A) => Promise<R>) {
  const queries = useQueryClient();
  return useMutation({ mutationFn: write, onSuccess: () => queries.invalidateQueries() });
}

export const useReview = () =>
  useQuery({ queryKey: ["review"], queryFn: () => api.GET("/api/v1/review").then(unwrap) });

/** Delivery moves on its own, so it is read again while anyone is watching. */
export const useDelivery = () =>
  useQuery({
    queryKey: ["delivery"],
    queryFn: () => api.GET("/api/v1/delivery").then(unwrap),
    refetchInterval: 5_000,
  });

export const useHistory = (limit = 50) =>
  useQuery({
    queryKey: ["history", limit],
    queryFn: () => api.GET("/api/v1/history", { params: { query: { limit } } }).then(unwrap),
  });

/**
 * The merge request's pipeline, polled while it runs and while a passed one merges. When the
 * merge request is gone -- merged -- everything is read again: the Candidate is now `main`.
 */
export const useApplyStatus = () => {
  const queries = useQueryClient();
  return useQuery({
    queryKey: ["apply"],
    queryFn: async () => {
      const before = queries.getQueryData<S["ApplyStatus"]>(["apply"]);
      const now = await api.GET("/api/v1/apply").then(unwrap);
      if (before?.merge_request && !now.merge_request) {
        void queries.invalidateQueries({ predicate: (q) => q.queryKey[0] !== "apply" });
      }
      return now;
    },
    refetchInterval: (query) =>
      query.state.data?.state === "pending" || query.state.data?.state === "success" ? 2_000 : false,
  });
};

export const useApply = () => useEdit(() => api.POST("/api/v1/apply").then(unwrap));
export const useReset = () => useEdit(() => api.POST("/api/v1/candidate/reset").then(done));

export const useCatalogs = () =>
  useQuery({ queryKey: ["catalogs"], queryFn: () => api.GET("/api/v1/catalogs").then(unwrap) });

export const usePutCatalog = () =>
  useEdit(({ name, body }: { name: string; body: S["CatalogWrite"] }) =>
    api.PUT("/api/v1/catalogs/{name}", { params: { path: { name } }, body }).then(unwrap),
  );

export const useDeleteCatalog = () =>
  useEdit((name: string) =>
    api.DELETE("/api/v1/catalogs/{name}", { params: { path: { name } } }).then(done),
  );

export const usePermissions = () =>
  useQuery({ queryKey: ["permissions"], queryFn: () => api.GET("/api/v1/permissions").then(unwrap) });

export const usePutGrants = () =>
  useEdit((grants: S["Grant"][]) => api.PUT("/api/v1/permissions/grants", { body: grants }).then(unwrap));

export const usePutEnforced = () =>
  useEdit((enforced: boolean) =>
    api.PUT("/api/v1/admin/permissions/enforced", { params: { query: { enforced } } }).then(unwrap),
  );

/** A document the configuration may not have yet: absent is `null`, not an error. */
async function optional<T>(read: Promise<{ data?: T; error?: unknown; response: Response }>) {
  const result = await read;
  return result.response.status === 404 ? null : unwrap(result);
}

export const useResourceGroups = () =>
  useQuery({
    queryKey: ["resource-groups"],
    queryFn: () => optional(api.GET("/api/v1/resource-groups")),
  });

export const usePutResourceGroups = () =>
  useEdit((body: S["ResourceGroups-Input"]) => api.PUT("/api/v1/resource-groups", { body }).then(unwrap));

export const useDeleteResourceGroups = () =>
  useEdit(() => api.DELETE("/api/v1/resource-groups").then(done));

export const useCertificateMapping = () =>
  useQuery({
    queryKey: ["certificate-mapping"],
    queryFn: () => optional(api.GET("/api/v1/certificate-mapping")),
  });

export const usePutCertificateMapping = () =>
  useEdit((body: S["CertificateMapping"]) =>
    api.PUT("/api/v1/certificate-mapping", { body }).then(unwrap),
  );

export const useDeleteCertificateMapping = () =>
  useEdit(() => api.DELETE("/api/v1/certificate-mapping").then(done));

export const useCertificates = () =>
  useQuery({
    queryKey: ["certificates"],
    queryFn: () => api.GET("/api/v1/client-certificates").then(unwrap),
  });

export const useUploadCertificate = () =>
  useEdit(({ name, archive }: { name: string; archive: File }) => {
    const form = new FormData();
    form.append("archive", archive);
    return putForm<S["ClientCertificate"]>(
      `/api/v1/client-certificates/${encodeURIComponent(name)}`,
      form,
    );
  });

export const useDeleteCertificate = () =>
  useEdit((name: string) =>
    api.DELETE("/api/v1/client-certificates/{name}", { params: { path: { name } } }).then(done),
  );

export type ServerFile = "config" | "coordinator" | "worker" | "node" | "log" | "event-listener";

export const useServerFile = (name: ServerFile) =>
  useQuery({
    queryKey: ["server", name],
    queryFn: () =>
      api.GET("/api/v1/admin/server/{name}", { params: { path: { name } } }).then(unwrap),
  });

export const usePutServerFile = () =>
  useEdit(({ name, properties }: { name: ServerFile; properties: Record<string, string> }) =>
    api
      .PUT("/api/v1/admin/server/{name}", { params: { path: { name } }, body: { properties } })
      .then(unwrap),
  );

export const useRawFiles = () =>
  useQuery({ queryKey: ["raw-files"], queryFn: () => api.GET("/api/v1/admin/files").then(unwrap) });

export const usePutRawFile = () =>
  useEdit(({ name, content }: { name: string; content: string }) =>
    api
      .PUT("/api/v1/admin/files/{name}", { params: { path: { name } }, body: { content } })
      .then(unwrap),
  );

export const useDeleteRawFile = () =>
  useEdit((name: string) =>
    api.DELETE("/api/v1/admin/files/{name}", { params: { path: { name } } }).then(done),
  );

export const useClearHalt = () => useEdit(() => api.DELETE("/api/v1/admin/halt").then(done));
