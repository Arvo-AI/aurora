"use client";

import React from "react";
import { FilterBar, FilterBarEnd, PageHeader } from "@/components/page/PageShell";
import { ClearFilters, FilterToggles, ListSearch } from "@/components/ui/list";

interface ConnectorHeaderProps {
  searchQuery: string;
  onSearchChange: (query: string) => void;
  selectedCategories: string[];
  onCategoryToggle: (category: string) => void;
  onCategoriesClear: () => void;
  availableCategories: string[];
}

/** The title, then the same bar the other pages have: the category filter and the search. */
export default function ConnectorHeader({
  searchQuery,
  onSearchChange,
  selectedCategories,
  onCategoryToggle,
  onCategoriesClear,
  availableCategories,
}: ConnectorHeaderProps) {
  const filtered = selectedCategories.length > 0 || searchQuery !== "";
  return (
    // A little more room under the bar than a table needs: a section heading follows it here.
    <div className="mb-8">
      <PageHeader title="Connectors" />
      <FilterBar>
        {availableCategories.length > 0 && (
          <FilterToggles
            label="Category"
            options={availableCategories}
            selected={selectedCategories}
            onToggle={onCategoryToggle}
            onClear={onCategoriesClear}
          />
        )}
        {filtered && <ClearFilters onClear={() => { onCategoriesClear(); onSearchChange(""); }} />}
        <FilterBarEnd>
          <ListSearch value={searchQuery} onChange={onSearchChange} label="Search connectors" />
        </FilterBarEnd>
      </FilterBar>
    </div>
  );
}
