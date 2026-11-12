import { describe, expect, it } from "vitest";

import { summarizeRun } from "./runSummary";

const step = (tool: string) => ({ tool });

describe("run summary", () => {
  it("counts categories in a fixed order with Russian plurals", () => {
    expect(
      summarizeRun([step("bash"), step("read_file"), step("read_file"), step("read_file")]),
    ).toBe("просмотрел 3 файла, выполнил 1 команду");
  });

  it("uses the many-form for five or more", () => {
    const steps = Array.from({ length: 5 }, () => step("read_file"));
    expect(summarizeRun(steps)).toBe("просмотрел 5 файлов");
  });

  it("orders by category, not by first appearance", () => {
    expect(summarizeRun([step("bash"), step("grep"), step("read_file")])).toBe(
      "просмотрел 2 файла, выполнил 1 команду",
    );
  });

  it("returns an empty string for unknown tools", () => {
    expect(summarizeRun([step("mystery")])).toBe("");
  });

  it("groups repeated tools of one category", () => {
    expect(summarizeRun([step("web_fetch"), step("literature")])).toBe("запросил 2 запроса");
  });

  it("leads with the delegations the run made", () => {
    expect(summarizeRun([step("read_file"), step("delegate")])).toBe(
      "запустил 1 подагента, просмотрел 1 файл",
    );
  });

  it("uses the few-form for two delegations", () => {
    expect(summarizeRun([step("delegate"), step("delegate")])).toBe("запустил 2 подагента");
  });
});
