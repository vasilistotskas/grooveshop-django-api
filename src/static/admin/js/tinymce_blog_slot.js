/**
 * TinyMCE setup callback for ``BlogPostTranslation.body``.
 *
 * Registers the toolbar button that places or moves the single
 * inside-the-article section marker
 * (``<div data-builder-slot="blog-post-middle"></div>``) at top-level
 * block position, renders it in the editor as a non-editable labelled
 * placeholder (styled through ``content_style`` only), and strips
 * editor-only attributes when TinyMCE serialises the HTML. The button
 * leaves one marker per post, the one the cursor is on when it is on one.
 * Only an editor's padding (``<br>``, blank text) is taken out of a
 * marker: content inside one reaches the server, which refuses the save.
 */
(function () {
	"use strict";

	var SLOT_ATTR = "data-builder-slot";
	var SLOT_VALUE = "blog-post-middle";
	var SLOT_SELECTOR = 'div[' + SLOT_ATTR + '="' + SLOT_VALUE + '"]';
	var BUTTON_NAME = "blog_slot_marker";
	var LABEL = "Place of the inside-the-article section";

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
		editor.undoManager.transact(function () {
			var body = editor.getBody();
			var dom = editor.dom;
			var topBlock = findTopLevelBlock(body, editor.selection.getNode());
			var selected = isSlotElement(topBlock) ? topBlock : null;

			var existing = body.querySelectorAll(SLOT_SELECTOR);
			for (var i = 0; i < existing.length; i++) {
				if (existing[i] !== selected) {
					dom.remove(existing[i]);
				}
			}

			if (selected) {
				editor.nodeChanged();
				return;
			}

			var marker = dom.create("div", {
				"data-builder-slot": SLOT_VALUE,
				contenteditable: "false",
			});

			if (topBlock && topBlock.parentNode === body) {
				body.insertBefore(marker, topBlock.nextSibling);
			} else {
				body.appendChild(marker);
			}

			var next = marker.nextSibling;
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
