/**
 * TinyMCE setup callback for ``BlogPostTranslation.body``.
 *
 * Registers the toolbar button that places or moves the single
 * inside-the-article section marker
 * (``<div data-builder-slot="blog-post-middle"></div>``) at top-level
 * block position, renders it in the editor as a non-editable labelled
 * placeholder (styled through ``content_style`` only), and strips
 * editor-only attributes when TinyMCE serialises the HTML.
 *
 * The button anchors on the selection's real start block
 * (``editor.selection.getStart(true)``) and refuses to place a marker
 * unless visible content appears both before and after the target
 * position (matching the server's ``has_visible_content`` rule),
 * showing a warning notification without modifying the document. When
 * placed, it keeps one marker per post and moves the cursor to the
 * first following editable top-level sibling. Only an editor's padding
 * (``<br>``, blank text) is taken out of a marker: content inside one
 * reaches the server, which refuses the save.
 */
(function () {
	"use strict";

	var SLOT_ATTR = "data-builder-slot";
	var SLOT_VALUE = "blog-post-middle";
	var SLOT_SELECTOR = 'div[' + SLOT_ATTR + '="' + SLOT_VALUE + '"]';
	var BUTTON_NAME = "blog_slot_marker";
	var LABEL = "Place of the inside-the-article section";
	var EDGE_MESSAGE =
		"The place of the inside-the-article section needs text above and below it. "
		+ "Put the cursor in a paragraph that has more text after it.";

	// Matches ``_SOURCE_ATTRIBUTES`` in ``src/core/utils/sanitize.py``.
	var SOURCE_ATTRIBUTES = {
		img: "src",
		iframe: "src",
		embed: "src",
		video: "src",
		audio: "src",
		source: "src",
		object: "data",
	};

	// Matches ``_HIDING_CLASSES`` in ``src/core/utils/sanitize.py``.
	var HIDING_CLASSES = ["collapse", "hidden", "invisible", "opacity-0", "sr-only"];

	/**
	 * DOM port of ``core.utils.sanitize._conceals``: the ``hidden`` attribute,
	 * a hiding style or class. The browser has parsed the style already.
	 */
	function isConcealed(el) {
		var style = el.style;
		return (
			el.hasAttribute("hidden")
			|| HIDING_CLASSES.some(function (name) {
				return el.classList.contains(name);
			})
			|| style.display === "none"
			|| style.visibility === "hidden"
			|| style.visibility === "collapse"
			|| style.contentVisibility === "hidden"
			|| (style.opacity !== "" && parseFloat(style.opacity) === 0)
		);
	}

	function isSlotNode(node) {
		return (
			!!node
			&& node.name === "div"
			&& node.attr(SLOT_ATTR) === SLOT_VALUE
		);
	}

	function isSlotElement(el) {
		return (
			!!el
			&& el.nodeType === 1
			&& el.nodeName === "DIV"
			&& el.getAttribute(SLOT_ATTR) === SLOT_VALUE
		);
	}

	function isBogusElement(el) {
		return !!el && el.nodeType === 1 && el.hasAttribute("data-mce-bogus");
	}

	function isIgnoredTopNode(node) {
		return isSlotElement(node) || isBogusElement(node);
	}

	function isEditableTopSibling(node) {
		if (!node || node.nodeType !== 1) {
			return false;
		}
		if (isBogusElement(node) || isSlotElement(node)) {
			return false;
		}
		return node.getAttribute("contenteditable") !== "false";
	}

	function findNextEditableSibling(node) {
		var current = node.nextSibling;
		while (current) {
			if (isEditableTopSibling(current)) {
				return current;
			}
			current = current.nextSibling;
		}
		return null;
	}

	/**
	 * DOM port of ``core.utils.sanitize.has_visible_content``: text outside
	 * a concealed subtree, an ``<svg>``, or media with a non-blank source.
	 * An ``<iframe>`` shows its source, never its own text.
	 */
	function hasVisibleContent(node) {
		if (!node) {
			return false;
		}
		if (node.nodeType === 3) {
			return (node.nodeValue || "").trim().length > 0;
		}
		if (node.nodeType !== 1) {
			return false;
		}
		if (isConcealed(node) || isBogusElement(node)) {
			return false;
		}
		var tag = node.nodeName.toLowerCase();
		if (tag === "svg") {
			return true;
		}
		var sourceAttr = SOURCE_ATTRIBUTES[tag];
		if (sourceAttr) {
			var src = node.getAttribute(sourceAttr);
			if (src && src.trim().length > 0) {
				return true;
			}
		}
		if (tag === "iframe") {
			return false;
		}
		var children = node.childNodes;
		for (var i = 0; i < children.length; i++) {
			if (hasVisibleContent(children[i])) {
				return true;
			}
		}
		return false;
	}

	function hasVisibleContentAround(body, anchor) {
		var beforeVisible = false;
		var afterVisible = false;
		var passedAnchor = false;
		var children = body.childNodes;
		for (var i = 0; i < children.length; i++) {
			var child = children[i];
			if (child === anchor) {
				if (!isIgnoredTopNode(child) && hasVisibleContent(child)) {
					beforeVisible = true;
				}
				passedAnchor = true;
				continue;
			}
			if (isIgnoredTopNode(child)) {
				continue;
			}
			if (!passedAnchor) {
				if (!beforeVisible && hasVisibleContent(child)) {
					beforeVisible = true;
				}
			} else if (!afterVisible && hasVisibleContent(child)) {
				afterVisible = true;
			}
		}
		return passedAnchor && beforeVisible && afterVisible;
	}

	function findTopLevelBlock(body, node) {
		var current = node;
		while (current && current !== body && current.parentNode !== body) {
			current = current.parentNode;
		}
		if (!current || current === body) {
			return null;
		}
		return current;
	}

	function placeMarker(editor) {
		var body = editor.getBody();
		var topBlock = findTopLevelBlock(body, editor.selection.getStart(true));
		var selected = isSlotElement(topBlock) ? topBlock : null;

		if (selected) {
			editor.undoManager.transact(function () {
				var dom = editor.dom;
				var existing = body.querySelectorAll(SLOT_SELECTOR);
				for (var i = 0; i < existing.length; i++) {
					if (existing[i] !== selected) {
						dom.remove(existing[i]);
					}
				}
				editor.nodeChanged();
			});
			return;
		}

		if (!topBlock || !hasVisibleContentAround(body, topBlock)) {
			editor.notificationManager.open({
				text: editor.translate(EDGE_MESSAGE),
				type: "warning",
				timeout: 8000,
			});
			return;
		}

		editor.undoManager.transact(function () {
			var dom = editor.dom;
			var existing = body.querySelectorAll(SLOT_SELECTOR);
			for (var i = 0; i < existing.length; i++) {
				dom.remove(existing[i]);
			}

			var marker = dom.create("div", {
				"data-builder-slot": SLOT_VALUE,
				contenteditable: "false",
			});

			body.insertBefore(marker, topBlock.nextSibling);

			var next = findNextEditableSibling(marker);
			if (!next) {
				next = dom.create("p");
				next.innerHTML = '<br data-mce-bogus="1">';
				body.appendChild(next);
			}

			editor.selection.setCursorLocation(next, 0);
			editor.nodeChanged();
		});
	}

	function isPadding(child) {
		return (
			child.name === "br"
			|| (child.type === 3 && /^\s*$/.test(child.value || ""))
		);
	}

	// Takes out only the padding an editor puts in an empty block. Any
	// other content stays, so the save reaches the server's content-loss
	// check (``core.utils.sanitize.lost_content``) and is refused there
	// instead of being dropped here.
	function removePadding(node) {
		var children = node.children();
		for (var i = 0; i < children.length; i++) {
			if (isPadding(children[i])) {
				children[i].remove();
			}
		}
	}

	function stripEditorAttrs(node) {
		node.attr("contenteditable", null);
		var attrs = node.attributes;
		if (attrs) {
			for (var i = attrs.length - 1; i >= 0; i--) {
				var name = attrs[i].name;
				if (name && name.indexOf("data-mce-") === 0) {
					node.attr(name, null);
				}
			}
		}
		removePadding(node);
	}

	window.grooveshopBlogSlotSetup = function (editor) {
		editor.on("PreInit", function () {
			editor.parser.addAttributeFilter(SLOT_ATTR, function (nodes) {
				for (var i = 0; i < nodes.length; i++) {
					var node = nodes[i];
					if (isSlotNode(node)) {
						node.attr("contenteditable", "false");
						removePadding(node);
					}
				}
			});

			editor.serializer.addAttributeFilter(SLOT_ATTR, function (nodes) {
				for (var i = 0; i < nodes.length; i++) {
					var node = nodes[i];
					if (isSlotNode(node)) {
						stripEditorAttrs(node);
					}
				}
			});
		});

		editor.on("init", function () {
			var body = editor.getBody();
			if (body) {
				body.style.setProperty(
					"--gs-blog-slot-label",
					JSON.stringify(editor.translate(LABEL))
				);
			}
		});

		editor.ui.registry.addButton(BUTTON_NAME, {
			icon: "page-break",
			tooltip: LABEL,
			onAction: function () {
				placeMarker(editor);
			},
		});
	};
})();
