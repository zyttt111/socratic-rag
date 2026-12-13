import type { TocNode } from "../../api/types";

interface TocTreeProps {
  nodes: TocNode[];
  activeSectionId: string | null;
  onSelect: (sectionId: string) => void;
}

/** 目录树：分组节点只显示标题，带 section_id 的节点可点击跳转。 */
export function TocTree({ nodes, activeSectionId, onSelect }: TocTreeProps) {
  return (
    <nav className="toc" aria-label="目录">
      <TocLevel nodes={nodes} activeSectionId={activeSectionId} onSelect={onSelect} depth={0} />
    </nav>
  );
}

interface TocLevelProps extends TocTreeProps {
  depth: number;
}

function TocLevel({ nodes, activeSectionId, onSelect, depth }: TocLevelProps) {
  return (
    <ul className="toc-list">
      {nodes.map((node) => {
        const active = node.section_id !== null && node.section_id === activeSectionId;
        return (
          <li key={`${node.order}:${node.title}`} className={`toc-item ${active ? "is-active" : ""}`}>
            {node.section_id ? (
              <button
                type="button"
                className="toc-link"
                aria-current={active ? "location" : undefined}
                style={{ paddingLeft: `${0.5 + depth * 1}rem` }}
                onClick={() => onSelect(node.section_id as string)}
              >
                {node.title}
              </button>
            ) : (
              <span
                className="toc-group"
                style={{ paddingLeft: `${0.5 + depth * 1}rem` }}
              >
                {node.title}
              </span>
            )}
            {node.children.length > 0 ? (
              <TocLevel
                nodes={node.children}
                activeSectionId={activeSectionId}
                onSelect={onSelect}
                depth={depth + 1}
              />
            ) : null}
          </li>
        );
      })}
    </ul>
  );
}
