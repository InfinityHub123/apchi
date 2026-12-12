import type { RouteObject } from "react-router-dom";

/**
 * Every screen, by the path it lives at. One table, so a link anywhere in the console and the
 * sidebar cannot disagree about where a screen is. Each screen is its own chunk, loaded when
 * first visited.
 */
const screen = (load: () => Promise<object>, name: string): Pick<RouteObject, "lazy"> => ({
  lazy: async () => {
    const Component = ((await load()) as Record<string, React.ComponentType | undefined>)[name];
    if (Component === undefined) throw new Error(`no screen named ${name}`);
    return { Component };
  },
});

const catalogs = screen(() => import("./screens/Catalogs"), "CatalogsScreen");

export const routes: RouteObject[] = [
  { index: true, ...screen(() => import("./screens/Overview"), "OverviewScreen") },
  { path: "review", ...screen(() => import("./screens/Review"), "ReviewScreen") },
  { path: "catalogs", ...catalogs },
  { path: "catalogs/:name", ...catalogs },
  { path: "permissions", ...screen(() => import("./screens/Permissions"), "PermissionsScreen") },
  { path: "resource-groups", ...screen(() => import("./screens/ResourceGroups"), "ResourceGroupsScreen") },
  { path: "certificate-mapping", ...screen(() => import("./screens/CertMapping"), "CertMappingScreen") },
  { path: "certificates", ...screen(() => import("./screens/Certificates"), "CertificatesScreen") },
  { path: "history", ...screen(() => import("./screens/History"), "HistoryScreen") },
  {
    path: "admin/server-configuration",
    ...screen(() => import("./screens/ServerConfiguration"), "ServerConfigurationScreen"),
  },
  { path: "admin/raw-files", ...screen(() => import("./screens/RawFiles"), "RawFilesScreen") },
  { path: "*", ...screen(() => import("./screens/NotFound"), "NotFound") },
];
