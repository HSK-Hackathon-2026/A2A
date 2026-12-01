// Keep React working on a page that the browser translates.
//
// Chrome's built-in translation (and similar extensions) swaps the text nodes React rendered for
// <font><font>…</font></font>. React still holds the original nodes, so a later update that removes a node, or
// inserts before one, fails with "NotFoundError: … is not a child of this node" and the whole page unmounts —
// a blank white screen for anyone reading the English UI translated. These two DOM calls are made tolerant:
// - removeChild of a node that moved elsewhere inside this element removes it from where it is now, and of a node
//   that is already gone is a no-op;
// - insertBefore a reference node that moved inserts before the ancestor that is still our child, or appends when
//   the reference is gone.
let installed = false;

export function installTranslationGuard(): void {
  if (installed || typeof Node !== "function" || !Node.prototype) return;
  installed = true;

  const removeChild = Node.prototype.removeChild;
  Node.prototype.removeChild = function <T extends Node>(this: Node, child: T): T {
    if (child.parentNode === this) return removeChild.call(this, child) as T;
    if (child.parentNode && this.contains(child)) return child.parentNode.removeChild(child);
    return child;
  };

  const insertBefore = Node.prototype.insertBefore;
  Node.prototype.insertBefore = function <T extends Node>(this: Node, node: T, ref: Node | null): T {
    if (!ref || ref.parentNode === this) return insertBefore.call(this, node, ref) as T;
    let anchor: Node | null = ref;
    while (anchor && anchor.parentNode !== this) anchor = anchor.parentNode;
    return insertBefore.call(this, node, anchor) as T;
  };
}
