import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { api } from "../api/client";
import type { SkillDetail, SkillItem } from "../api/types";
import {
  ALL_CATEGORIES,
  applySkillPolicy,
  DEFAULT_FILTERS,
  filterSkills,
  SkillPreviewDialog,
  SkillsCatalog,
  skillCategories,
  skillPolicyPatch,
} from "./SkillsView";

vi.mock("../api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api/client")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      setSkillPolicy: vi.fn(),
    },
  };
});

function skill(overrides: Partial<SkillItem> = {}): SkillItem {
  return {
    name: "fastq-qc",
    description: "Контроль качества коротких ридов",
    when: "FASTQ перед сборкой",
    category: "qc",
    pipelines: ["fastq-qc-local"],
    version: "2",
    source: "bundled",
    path: "/skills/fastq-qc/SKILL.md",
    enabled: true,
    pinned: false,
    required: false,
    unknown_pipelines: [],
    ...overrides,
  };
}

function detail(overrides: Partial<SkillDetail> = {}): SkillDetail {
  return { ...skill(overrides), body: "# Когда применять\n\nЗапускайте fastp." };
}

function catalog(props: Partial<Parameters<typeof SkillsCatalog>[0]> = {}): string {
  const skills = props.skills ?? [
    skill(),
    skill({
      name: "sarek",
      description: "Герминальные варианты",
      when: "WGS, VCF",
      category: "assembly",
      source: "user",
      enabled: false,
      pipelines: ["sarek"],
    }),
  ];
  const filters = props.filters ?? DEFAULT_FILTERS;
  const visible = props.visible ?? filterSkills(skills, filters);
  return renderToStaticMarkup(
    createElement(SkillsCatalog, {
      skills,
      visible,
      categories: skillCategories(skills),
      filters,
      loading: false,
      error: null,
      busy: null,
      onFilters: () => {},
      onPreview: () => {},
      onToggle: () => {},
      onPolicy: () => {},
      onRetry: () => {},
      onCreate: () => {},
      ...props,
    }),
  );
}

function preview(props: Partial<Parameters<typeof SkillPreviewDialog>[0]> = {}): string {
  return renderToStaticMarkup(
    createElement(SkillPreviewDialog, {
      name: "fastq-qc",
      detail: detail(),
      loading: false,
      busy: null,
      onClose: () => {},
      onEdit: () => {},
      onDelete: () => {},
      ...props,
    }),
  );
}

beforeEach(() => {
  vi.mocked(api.setSkillPolicy).mockReset();
});

describe("filterSkills", () => {
  it("searches the name, the description and the when hint, ignoring case", () => {
    const skills = [
      skill(),
      skill({
        name: "sarek",
        description: "Герминальные варианты",
        when: "WGS, VCF",
        category: "assembly",
        source: "user",
      }),
    ];
    expect(filterSkills(skills, { ...DEFAULT_FILTERS, query: "FASTQ" })).toEqual([skills[0]]);
    expect(filterSkills(skills, { ...DEFAULT_FILTERS, query: "герминальные" })).toEqual([
      skills[1],
    ]);
    expect(filterSkills(skills, { ...DEFAULT_FILTERS, query: "vcf" })).toEqual([skills[1]]);
  });

  it("does not search the pipelines: a missing pipeline must not hide a skill", () => {
    const skills = [skill({ pipelines: ["needle-pipeline"] })];
    expect(filterSkills(skills, { ...DEFAULT_FILTERS, query: "needle-pipeline" })).toEqual([]);
  });

  it("narrows by category and by source together", () => {
    const skills = [
      skill(),
      skill({ name: "sarek", category: "assembly", source: "user" }),
      skill({ name: "my-qc", category: "qc", source: "user" }),
    ];
    expect(
      filterSkills(skills, { ...DEFAULT_FILTERS, category: "qc" }).map((item) => item.name),
    ).toEqual(["fastq-qc", "my-qc"]);
    expect(
      filterSkills(skills, { ...DEFAULT_FILTERS, category: "qc", source: "user" }).map(
        (item) => item.name,
      ),
    ).toEqual(["my-qc"]);
    expect(
      filterSkills(skills, { ...DEFAULT_FILTERS, source: "bundled" }).map((item) => item.name),
    ).toEqual(["fastq-qc"]);
  });

  it("keeps everything for the empty query and the all-categories chip", () => {
    const skills = [skill(), skill({ name: "sarek", category: "assembly" })];
    expect(filterSkills(skills, DEFAULT_FILTERS)).toHaveLength(2);
    expect(filterSkills(skills, { ...DEFAULT_FILTERS, query: "   " })).toHaveLength(2);
    expect(DEFAULT_FILTERS.category).toBe(ALL_CATEGORIES);
  });
});

describe("skillCategories", () => {
  it("derives one alphabetical chip per distinct category", () => {
    const skills = [
      skill({ category: "qc" }),
      skill({ name: "sarek", category: "assembly" }),
      skill({ name: "fastp", category: "qc" }),
    ];
    expect(skillCategories(skills)).toEqual(["assembly", "qc"]);
  });

  it("falls back to general for a row written before the category existed", () => {
    expect(skillCategories([skill({ category: "" })])).toEqual(["general"]);
  });
});

describe("skillPolicyPatch", () => {
  it("pinning a disabled skill enables it, unpinning only clears the pin", () => {
    expect(skillPolicyPatch(skill({ pinned: false, enabled: false }), "pin")).toEqual({
      pinned: true,
      enabled: true,
    });
    expect(skillPolicyPatch(skill({ pinned: true }), "pin")).toEqual({ pinned: false });
  });

  it("toggles required as a single strong flag", () => {
    expect(skillPolicyPatch(skill({ required: false }), "require")).toEqual({ required: true });
    expect(skillPolicyPatch(skill({ required: true }), "require")).toEqual({ required: false });
  });
});

describe("applySkillPolicy", () => {
  it("sends the pin patch to the client and returns the updated skill", async () => {
    const updated = detail({ pinned: true, enabled: true });
    vi.mocked(api.setSkillPolicy).mockResolvedValue(updated);

    const result = await applySkillPolicy(skill({ pinned: false }), "pin");

    expect(api.setSkillPolicy).toHaveBeenCalledWith("fastq-qc", {
      pinned: true,
      enabled: true,
    });
    expect(result).toBe(updated);
  });

  it("sends the required flag to the client", async () => {
    vi.mocked(api.setSkillPolicy).mockResolvedValue(detail({ required: true, pinned: true }));

    await applySkillPolicy(skill({ required: false }), "require");

    expect(api.setSkillPolicy).toHaveBeenCalledWith("fastq-qc", { required: true });
  });
});

describe("SkillsCatalog", () => {
  it("draws one card per visible skill with its badges, version and pipelines", () => {
    const html = catalog();
    expect(html).toContain("fastq-qc");
    expect(html).toContain("Контроль качества коротких ридов");
    expect(html).toContain("FASTQ перед сборкой");
    expect(html).toContain("v2");
    expect(html).toContain("fastq-qc-local");
    expect(html).toContain("встроенный");
    expect(html).toContain("мой");
    expect(html).toContain("2 из 2 · включено 1");
  });

  it("shows only the cards the search and the category chip keep", () => {
    const byQuery = catalog({ filters: { ...DEFAULT_FILTERS, query: "vcf" } });
    expect(byQuery).toContain("sarek");
    expect(byQuery).not.toContain("fastq-qc");
    expect(byQuery).toContain("1 из 2 · включено 1");

    const byCategory = catalog({ filters: { ...DEFAULT_FILTERS, category: "assembly" } });
    expect(byCategory).toContain("sarek");
    expect(byCategory).not.toContain("fastq-qc");
  });

  it("disables the switch and the pin of a required skill and says why", () => {
    const html = catalog({
      skills: [skill({ required: true, pinned: true })],
      visible: [skill({ required: true, pinned: true })],
    });
    expect(html).toMatch(/role="switch"[^>]*disabled/);
    expect(html).toContain("Обязательный скилл нельзя выключить");
    expect(html).toContain("Снимите обязательность, чтобы выключить");
    expect(html).toMatch(/aria-label="Открепить скилл fastq-qc"[^>]*disabled/);
  });

  it("marks the pin of a pinned skill as pressed", () => {
    const html = catalog({
      skills: [skill({ pinned: true })],
      visible: [skill({ pinned: true })],
    });
    expect(html).toMatch(/aria-pressed="true"[^>]*aria-label="Открепить скилл fastq-qc"/);
  });

  it("shows the error with a retry instead of the grid", () => {
    const html = catalog({ skills: [], visible: [], error: "503 Service Unavailable" });
    expect(html).toContain("Не удалось загрузить скиллы");
    expect(html).toContain("503 Service Unavailable");
    expect(html).toContain("Повторить");
    expect(html).not.toContain("Каталог скиллов");
  });

  it("tells an empty catalog apart from an empty filter result", () => {
    const empty = catalog({ skills: [], visible: [] });
    expect(empty).toContain("Скиллов пока нет");
    expect(empty).toContain("Новый скилл");

    const noResults = catalog({ filters: { ...DEFAULT_FILTERS, query: "zzz" } });
    expect(noResults).toContain("Ничего не найдено");
    expect(noResults).toContain("Сбросить фильтры");
  });

  it("renders skeletons while loading", () => {
    const html = catalog({ loading: true, visible: [] });
    expect(html).toContain("Загружаю…");
    expect(html).toContain("sv-skeleton");
  });
});

describe("SkillPreviewDialog", () => {
  it("shows the markdown body and the edit action of a user skill", () => {
    const html = preview({ detail: detail({ source: "user" }) });
    expect(html).toContain("Запускайте fastp.");
    expect(html).toContain("Редактировать");
    expect(html).toContain("Удалить");
  });

  it("keeps a bundled skill read-only", () => {
    const html = preview();
    expect(html).toContain("Встроенный скилл только для чтения.");
    expect(html).not.toContain("Редактировать");
    expect(html).not.toContain("Удалить");
  });

  it("warns about pipelines missing from this build", () => {
    const html = preview({ detail: detail({ unknown_pipelines: ["sarek"] }) });
    expect(html).toContain("отсутствующие пайплайны");
    expect(html).toContain("sarek");
  });

  it("renders a skeleton while the body loads", () => {
    const html = preview({ detail: null, loading: true });
    expect(html).toContain("sv-preview-skeleton");
  });
});
