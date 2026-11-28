const key = new URLSearchParams(window.location.search).get("key") || "";
const batchId = createBatchId();
const uploads = [];
let activeUpload = false;
let toastTimer = null;
let selectedFolder = "";
let foldersLoaded = false;
let currentMainFolderPath = "";
let currentMainFolderName = "";
let browserCurrentPath = "";
let browserParentPath = null;

const elements = {
  photoInput: document.querySelector("#photoInput"),
  fileInput: document.querySelector("#fileInput"),
  dropZone: document.querySelector("#dropZone"),
  statusDot: document.querySelector("#statusDot"),
  connectionTitle: document.querySelector("#connectionTitle"),
  connectionDetail: document.querySelector("#connectionDetail"),
  queueSection: document.querySelector("#queueSection"),
  fileList: document.querySelector("#fileList"),
  summary: document.querySelector("#summary"),
  clearButton: document.querySelector("#clearButton"),
  saveLocation: document.querySelector("#saveLocation"),
  toast: document.querySelector("#toast"),
  folderSelect: document.querySelector("#folderSelect"),
  folderBase: document.querySelector("#folderBase"),
  folderHint: document.querySelector("#folderHint"),
  newFolderInput: document.querySelector("#newFolderInput"),
  createFolderButton: document.querySelector("#createFolderButton"),
  showMainFolderButton: document.querySelector("#showMainFolderButton"),
  mainFolderPicker: document.querySelector("#mainFolderPicker"),
  closeMainFolderButton: document.querySelector("#closeMainFolderButton"),
  mainFolderBrowserPath: document.querySelector("#mainFolderBrowserPath"),
  browseRootsButton: document.querySelector("#browseRootsButton"),
  browseParentButton: document.querySelector("#browseParentButton"),
  selectMainFolderButton: document.querySelector("#selectMainFolderButton"),
  mainFolderList: document.querySelector("#mainFolderList"),
  mainFolderBrowserStatus: document.querySelector("#mainFolderBrowserStatus"),
};

function createBatchId() {
  const now = new Date();
  const pad = (value) => String(value).padStart(2, "0");
  return [
    "iPhone",
    `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`,
    `${pad(now.getHours())}-${pad(now.getMinutes())}-${pad(now.getSeconds())}`,
  ].join("_");
}

function formatBytes(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  const units = ["KB", "MB", "GB"];
  let value = bytes / 1024;
  let index = 0;
  while (value >= 1024 && index < units.length - 1) {
    value /= 1024;
    index += 1;
  }
  return `${value.toFixed(value >= 10 ? 1 : 2)} ${units[index]}`;
}

function showToast(message) {
  elements.toast.textContent = message;
  elements.toast.classList.add("visible");
  window.clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => {
    elements.toast.classList.remove("visible");
  }, 2400);
}

function setConnection(state, title, detail) {
  elements.statusDot.classList.remove("online", "offline");
  if (state) elements.statusDot.classList.add(state);
  elements.connectionTitle.textContent = title;
  elements.connectionDetail.textContent = detail;
}

function updateFolderHint(outputDirectory = "") {
  const base = outputDirectory || elements.folderBase.textContent || "当前目录";
  const destination = selectedFolder
    ? `${base} / ${selectedFolder}`
    : `${base} / 自动按日期新建`;
  elements.folderHint.textContent = `本次上传保存到“${destination}”。`;
  elements.saveLocation.textContent = `电脑端保存到“${destination}”。`;
}

function setMainFolder(outputDirectory = "", outputDirectoryPath = "") {
  if (outputDirectory) currentMainFolderName = outputDirectory;
  if (outputDirectoryPath) currentMainFolderPath = outputDirectoryPath;
  elements.folderBase.textContent =
    currentMainFolderPath || currentMainFolderName || "当前目录";
  elements.folderBase.title = currentMainFolderPath;
}

function renderFolders(
  folders,
  outputDirectory = "",
  outputDirectoryPath = "",
) {
  const previousSelection = selectedFolder;
  setMainFolder(outputDirectory, outputDirectoryPath);
  elements.folderSelect.replaceChildren();

  const automaticOption = document.createElement("option");
  automaticOption.value = "";
  automaticOption.textContent = "自动按日期新建文件夹";
  elements.folderSelect.append(automaticOption);

  folders.forEach((folder) => {
    const option = document.createElement("option");
    option.value = folder;
    option.textContent = folder;
    elements.folderSelect.append(option);
  });

  const selectionExists = previousSelection && folders.includes(previousSelection);
  selectedFolder = selectionExists ? previousSelection : "";
  elements.folderSelect.value = selectedFolder;
  updateFolderHint(outputDirectory);
}

async function loadFolders(outputDirectory = "", outputDirectoryPath = "") {
  if (!key) return;
  try {
    const response = await fetch("/api/folders", {
      headers: { "X-Transfer-Key": key },
      cache: "no-store",
    });
    if (!response.ok) return;
    const data = await response.json();
    renderFolders(
      Array.isArray(data.folders) ? data.folders : [],
      outputDirectory,
      outputDirectoryPath,
    );
    foldersLoaded = true;
  } catch {
    // Connection status is reported by checkConnection.
  }
}

async function checkConnection() {
  if (!key) {
    setConnection("offline", "缺少配对码", "请重新扫描电脑上的二维码。");
    return;
  }

  try {
    const response = await fetch("/api/status", {
      headers: { "X-Transfer-Key": key },
      cache: "no-store",
    });
    if (!response.ok) throw new Error("unauthorized");
    const data = await response.json();
    setConnection("online", "电脑已连接", "可以开始传输照片");
    const mainFolderChanged =
      Boolean(currentMainFolderPath) &&
      Boolean(data.outputDirectoryPath) &&
      data.outputDirectoryPath !== currentMainFolderPath;
    if (mainFolderChanged) {
      selectedFolder = "";
      foldersLoaded = false;
    }
    setMainFolder(data.outputDirectory, data.outputDirectoryPath);
    if (!foldersLoaded) {
      await loadFolders(data.outputDirectory, data.outputDirectoryPath);
    } else {
      updateFolderHint(data.outputDirectory);
    }
  } catch {
    setConnection("offline", "电脑连接已断开", "确认电脑程序仍在运行，并连接同一 Wi-Fi。");
  }
}

function setMainFolderBrowserBusy(busy) {
  elements.browseRootsButton.disabled = busy;
  elements.browseParentButton.disabled = busy || !browserParentPath;
  elements.selectMainFolderButton.disabled = busy || !browserCurrentPath;
}

function renderMainFolderBrowser(data) {
  browserCurrentPath = data.path || "";
  browserParentPath = data.parent || null;
  elements.mainFolderBrowserPath.textContent = browserCurrentPath || "所有磁盘";
  elements.mainFolderList.replaceChildren();

  const directories = Array.isArray(data.directories) ? data.directories : [];
  directories.forEach((directory) => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "browser-directory";

    const name = document.createElement("span");
    name.textContent = directory.name;
    const arrow = document.createElement("span");
    arrow.textContent = "›";
    arrow.setAttribute("aria-hidden", "true");
    button.append(name, arrow);
    button.addEventListener("click", () => browseMainFolder(directory.path));
    elements.mainFolderList.append(button);
  });

  if (!directories.length) {
    const empty = document.createElement("p");
    empty.className = "browser-empty";
    empty.textContent = "这里没有可进入的子文件夹";
    elements.mainFolderList.append(empty);
  }

  elements.mainFolderBrowserStatus.textContent = data.truncated
    ? "文件夹过多，仅显示前 500 个。"
    : "";
  setMainFolderBrowserBusy(false);
}

async function browseMainFolder(path) {
  elements.mainFolderBrowserStatus.textContent = "正在读取电脑文件夹…";
  setMainFolderBrowserBusy(true);
  try {
    const response = await fetch(
      `/api/browse?path=${encodeURIComponent(path || "")}`,
      {
        headers: { "X-Transfer-Key": key },
        cache: "no-store",
      },
    );
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || `电脑返回 ${response.status}`);
    renderMainFolderBrowser(data);
  } catch (error) {
    elements.mainFolderBrowserStatus.textContent =
      error.message || "无法读取电脑文件夹";
    setMainFolderBrowserBusy(false);
  }
}

async function selectMainFolder() {
  if (!browserCurrentPath) return;
  elements.mainFolderBrowserStatus.textContent = "正在切换电脑主文件夹…";
  setMainFolderBrowserBusy(true);
  try {
    const response = await fetch("/api/output-directory", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Transfer-Key": key,
      },
      body: JSON.stringify({ path: browserCurrentPath }),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || `电脑返回 ${response.status}`);

    currentMainFolderPath = data.outputDirectoryPath || browserCurrentPath;
    currentMainFolderName = data.outputDirectory || currentMainFolderName;
    selectedFolder = "";
    foldersLoaded = false;
    setMainFolder(currentMainFolderName, currentMainFolderPath);
    await loadFolders(currentMainFolderName, currentMainFolderPath);
    elements.mainFolderPicker.hidden = true;
    showToast(`主文件夹已切换为“${currentMainFolderName}”`);
  } catch (error) {
    elements.mainFolderBrowserStatus.textContent =
      error.message || "无法切换主文件夹";
    setMainFolderBrowserBusy(false);
  }
}

function addFiles(fileList) {
  const files = Array.from(fileList || []);
  if (!files.length) return;

  files.forEach((file) => {
    const entry = {
      id: `${Date.now()}-${Math.random().toString(16).slice(2)}`,
      file,
      progress: 0,
      state: "waiting",
      error: "",
      folder: selectedFolder,
    };
    uploads.push(entry);
    renderUpload(entry);
  });

  elements.queueSection.hidden = false;
  updateSummary();
  processQueue();
}

function uploadEl(entry) {
  return document.querySelector(`[data-upload-id="${entry.id}"]`);
}

function renderUpload(entry) {
  const item = document.createElement("li");
  item.className = "file-item";
  item.dataset.uploadId = entry.id;
  item.innerHTML = `
    <div class="file-row">
      <div class="file-icon">${fileTypeLabel(entry.file)}</div>
      <div class="file-text">
        <div class="file-name"></div>
        <div class="file-meta"></div>
      </div>
      <div class="file-state">等待</div>
    </div>
    <div class="progress-track"><div class="progress-bar"></div></div>
  `;
  item.querySelector(".file-name").textContent = entry.file.name || "未命名文件";
  item.querySelector(".file-meta").textContent = formatBytes(entry.file.size);
  elements.fileList.append(item);
}

function fileTypeLabel(file) {
  const extension = (file.name.split(".").pop() || "").toUpperCase();
  if (["HEIC", "HEIF", "JPG", "JPEG", "PNG", "WEBP"].includes(extension)) {
    return extension === "JPEG" ? "JPG" : extension;
  }
  if (file.type.startsWith("video/")) return "VID";
  return "FILE";
}

function updateEntry(entry, changes) {
  Object.assign(entry, changes);
  const item = uploadEl(entry);
  if (!item) return;

  const stateElement = item.querySelector(".file-state");
  const progressBar = item.querySelector(".progress-bar");

  progressBar.style.width = `${entry.progress}%`;
  stateElement.className = "file-state";

  if (entry.state === "uploading") {
    stateElement.textContent = `${Math.round(entry.progress)}%`;
  } else if (entry.state === "success") {
    item.classList.add("complete");
    stateElement.classList.add("success");
    stateElement.textContent = "已完成";
  } else if (entry.state === "error") {
    item.classList.add("error");
    stateElement.classList.add("error");
    stateElement.textContent = "失败";
    item.querySelector(".file-meta").textContent = entry.error || "传输失败";
  } else {
    stateElement.textContent = "等待";
  }
}

function updateSummary() {
  const ready = uploads.filter((entry) => entry.state === "success").length;
  const failed = uploads.filter((entry) => entry.state === "error").length;
  const pending = uploads.filter(
    (entry) => entry.state === "waiting" || entry.state === "uploading",
  ).length;
  const totalBytes = uploads
    .filter((entry) => entry.state === "success")
    .reduce((sum, entry) => sum + entry.file.size, 0);

  const parts = [];
  if (ready) parts.push(`完成 ${ready} 个，共 ${formatBytes(totalBytes)}`);
  if (pending) parts.push(`待传 ${pending} 个`);
  if (failed) parts.push(`失败 ${failed} 个`);
  elements.summary.textContent = parts.join(" · ") || "还没有文件";
}

async function processQueue() {
  if (activeUpload) return;
  const next = uploads.find((entry) => entry.state === "waiting");
  if (!next) return;

  activeUpload = true;
  updateEntry(next, { state: "uploading", progress: 0 });
  updateSummary();

  try {
    await uploadFile(next);
    updateEntry(next, { state: "success", progress: 100 });
  } catch (error) {
    updateEntry(next, {
      state: "error",
      error: error.message || "网络连接中断",
    });
  }

  activeUpload = false;
  updateSummary();
  processQueue();
}

function uploadFile(entry) {
  return new Promise((resolve, reject) => {
    const request = new XMLHttpRequest();
    request.open("POST", "/api/upload");
    request.setRequestHeader("X-Transfer-Key", key);
    request.setRequestHeader("X-Filename", encodeURIComponent(entry.file.name || "photo"));
    request.setRequestHeader("X-Batch", encodeURIComponent(batchId));
    if (entry.folder) {
      request.setRequestHeader("X-Folder", encodeURIComponent(entry.folder));
    }
    request.setRequestHeader("Content-Type", "application/octet-stream");

    request.upload.addEventListener("progress", (event) => {
      if (!event.lengthComputable) return;
      updateEntry(entry, { progress: (event.loaded / event.total) * 100 });
    });

    request.addEventListener("load", () => {
      if (request.status >= 200 && request.status < 300) {
        resolve();
        return;
      }
      let message = `电脑返回 ${request.status}`;
      try {
        const response = JSON.parse(request.responseText);
        if (response.error) message = response.error;
      } catch {
        // Keep the HTTP status when the response is not JSON.
      }
      reject(new Error(message));
    });

    request.addEventListener("error", () => {
      reject(new Error("连接中断，请确认电脑仍在运行"));
    });
    request.addEventListener("abort", () => {
      reject(new Error("传输已取消"));
    });

    request.send(entry.file);
  });
}

elements.photoInput.addEventListener("change", (event) => {
  addFiles(event.target.files);
  event.target.value = "";
});

elements.fileInput.addEventListener("change", (event) => {
  addFiles(event.target.files);
  event.target.value = "";
});

elements.folderSelect.addEventListener("change", () => {
  selectedFolder = elements.folderSelect.value;
  updateFolderHint();
});

elements.showMainFolderButton.addEventListener("click", () => {
  elements.mainFolderPicker.hidden = false;
  browseMainFolder(currentMainFolderPath);
});

elements.closeMainFolderButton.addEventListener("click", () => {
  elements.mainFolderPicker.hidden = true;
});

elements.browseRootsButton.addEventListener("click", () => {
  browseMainFolder("");
});

elements.browseParentButton.addEventListener("click", () => {
  if (browserParentPath) browseMainFolder(browserParentPath);
});

elements.selectMainFolderButton.addEventListener("click", selectMainFolder);

elements.createFolderButton.addEventListener("click", async () => {
  const folderName = elements.newFolderInput.value.trim();
  if (!folderName) {
    showToast("请先输入子文件夹名称");
    elements.newFolderInput.focus();
    return;
  }

  elements.createFolderButton.disabled = true;
  try {
    const response = await fetch("/api/folders", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Transfer-Key": key,
      },
      body: JSON.stringify({ name: folderName }),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(data.error || `电脑返回 ${response.status}`);
    }

    selectedFolder = data.folder;
    elements.newFolderInput.value = "";
    foldersLoaded = false;
    await loadFolders();
    elements.folderSelect.value = selectedFolder;
    updateFolderHint();
    showToast(`已选择“${selectedFolder}”`);
  } catch (error) {
    showToast(error.message || "无法新建文件夹");
  } finally {
    elements.createFolderButton.disabled = false;
  }
});

elements.newFolderInput.addEventListener("keydown", (event) => {
  if (event.key === "Enter") {
    event.preventDefault();
    elements.createFolderButton.click();
  }
});

elements.clearButton.addEventListener("click", () => {
  for (let index = uploads.length - 1; index >= 0; index -= 1) {
    if (uploads[index].state === "success") {
      const element = uploadEl(uploads[index]);
      if (element) element.remove();
      uploads.splice(index, 1);
    }
  }
  elements.queueSection.hidden = uploads.length === 0;
  updateSummary();
});

["dragenter", "dragover"].forEach((eventName) => {
  elements.dropZone.addEventListener(eventName, (event) => {
    event.preventDefault();
    elements.dropZone.classList.add("dragging");
  });
});

["dragleave", "drop"].forEach((eventName) => {
  elements.dropZone.addEventListener(eventName, (event) => {
    event.preventDefault();
    elements.dropZone.classList.remove("dragging");
  });
});

elements.dropZone.addEventListener("drop", (event) => {
  addFiles(event.dataTransfer.files);
});

document.addEventListener("visibilitychange", () => {
  if (!document.hidden) checkConnection();
});

checkConnection();
window.setInterval(checkConnection, 5000);
