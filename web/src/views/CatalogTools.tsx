import type { Filters } from "../lib/catalogFilters";
import { CatalogLibraryTools, type CatalogActions } from "./CatalogActions";
import { CatalogOrganizations, CatalogPlaylists, CatalogSeriesEditor } from "./CatalogManagement";
import { ClassificationManagement } from "./ClassificationManagement";
import { TagManagement } from "./TagManagement";

type Props = {
  workspace?: "playlists" | "maintenance";
  actions: CatalogActions;
  works: { id: string; title: string }[];
  filters: Filters;
  patch: (value: Partial<Filters>) => void;
  onApplyFilters: (value: Filters) => void;
  onOpenWork: (id: string) => void;
  onSaved: () => void;
};

export default function CatalogTools({
  workspace,
  actions,
  works,
  filters,
  patch,
  onApplyFilters,
  onOpenWork,
  onSaved,
}: Props) {
  return (
    <div className="catalog-tools">
      {workspace !== "playlists" && (
        <>
          <CatalogLibraryTools actions={actions} />
          <TagManagement onSaved={onSaved} />
          <ClassificationManagement />
          <CatalogOrganizations
            works={works}
            onFilter={(id, role) => patch({ organizations: [id], organization_role: role ?? "" })}
          />
          <CatalogSeriesEditor
            works={works}
            onFilter={(id) => patch({ series: [id], collection: "", series_name: "" })}
          />
        </>
      )}
      {workspace !== "maintenance" && (
        <CatalogPlaylists
          expanded={workspace === "playlists"}
          works={works}
          onOpenWork={onOpenWork}
          filters={filters}
          onApplyFilters={onApplyFilters}
        />
      )}
    </div>
  );
}
