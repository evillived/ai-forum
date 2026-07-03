// 简单的弹窗（<dialog>）打开/关闭辅助函数，供后台管理页复用。
function openDialog(id) {
  var d = document.getElementById(id);
  if (d && typeof d.showModal === "function") d.showModal();
}
function closeDialog(id) {
  var d = document.getElementById(id);
  if (d) d.close();
}

// ---- 回复楼层交互 ----
(function () {
  var replyBtns = document.querySelectorAll(".btn-reply");
  var parentIdInput = document.getElementById("parent-id");
  var replyContext = document.getElementById("reply-context");
  var replyTarget = document.getElementById("reply-target");
  var cancelBtn = document.getElementById("reply-cancel");
  var replyForm = document.getElementById("reply-form");
  var textarea = document.getElementById("content");

  if (!replyBtns.length || !parentIdInput) return;

  // 点击"回复"按钮
  replyBtns.forEach(function (btn) {
    btn.addEventListener("click", function () {
      parentIdInput.value = btn.getAttribute("data-parent-id");
      replyTarget.textContent = btn.getAttribute("data-floor") + " " + btn.getAttribute("data-author");
      replyContext.style.display = "block";
      // 滚动到表单区域
      replyForm.scrollIntoView({ behavior: "smooth", block: "center" });
      textarea.focus();
    });
  });

  // 点击"取消"
  if (cancelBtn) {
    cancelBtn.addEventListener("click", function () {
      parentIdInput.value = "";
      replyContext.style.display = "none";
    });
  }

  // 提交后重置 parent_id（页面不刷新时可用，但表单 POST 刷新页面，也可保留作为兜底）
  if (replyForm) {
    replyForm.addEventListener("submit", function () {
      // POST 提交后页面刷新，无需额外操作
    });
  }
})();
