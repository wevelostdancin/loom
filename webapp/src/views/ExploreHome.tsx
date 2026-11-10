/**
 * Explore home (spec §4.1) — the start screen of the research ecosystem.
 *
 * The shell reaches it from the Welcome chooser and from the rail. The topics,
 * counters, recents and quick start live here (Task 14).
 */

import { PageHeader } from "../ui/PageHeader";

import "./ExploreHome.css";

export function ExploreHome() {
  return (
    <div className="content-wide eh">
      <PageHeader
        title="Loom Explore"
        description="Исследуйте, экспериментируйте, создавайте: темы, корпус, гипотезы и отчёт."
      />
    </div>
  );
}
