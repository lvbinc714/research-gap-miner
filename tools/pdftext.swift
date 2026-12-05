import Foundation
import PDFKit

// pdftext — PDFKit 逐页文本提取辅助程序
// 用法: pdftext <path>
// 成功输出: {"page_count": N, "pages": [{"page": 1, "text": "..."}], "metadata": {...}}
// 失败输出: {"error": {"code": "...", "message": "..."}, "page_count": N?}

func writeJSONAndExit(_ object: [String: Any], code: Int32) -> Never {
    let data: Data
    if JSONSerialization.isValidJSONObject(object),
       let encoded = try? JSONSerialization.data(withJSONObject: object, options: [.sortedKeys]) {
        data = encoded
    } else {
        data = Data("{\"error\":{\"code\":\"internal\",\"message\":\"json encoding failed\"}}".utf8)
    }
    FileHandle.standardOutput.write(data)
    FileHandle.standardOutput.write(Data("\n".utf8))
    exit(code)
}

func fail(_ code: String, _ message: String, pageCount: Int? = nil) -> Never {
    var error: [String: Any] = ["code": code, "message": message]
    var output: [String: Any] = [:]
    if let count = pageCount {
        error["page_count"] = count
        output["page_count"] = count
    }
    output["error"] = error
    writeJSONAndExit(output, code: 1)
}

let args = CommandLine.arguments
guard args.count > 1 else {
    fail("usage", "usage: pdftext <path>")
}

let path = args[1]
let url = URL(fileURLWithPath: path)
guard FileManager.default.fileExists(atPath: path) else {
    fail("not_found", "file does not exist")
}
guard let document = PDFDocument(url: url) else {
    fail("cannot_open", "cannot open PDF (corrupt or unsupported)")
}
if document.isLocked {
    fail("encrypted", "PDF is encrypted or password protected", pageCount: document.pageCount)
}

let pageCount = document.pageCount
if pageCount <= 0 {
    fail("no_pages", "PDF has no pages")
}
if pageCount > 300 {
    fail("too_many_pages", "PDF has more than 300 pages", pageCount: pageCount)
}

var pages: [[String: Any]] = []
var totalCharacters = 0
for index in 0..<pageCount {
    let text = document.page(at: index)?.string ?? ""
    totalCharacters += text.count
    pages.append(["page": index + 1, "text": text])
}
if totalCharacters == 0 {
    fail("no_text", "no extractable text (possibly a scanned PDF)", pageCount: pageCount)
}

var metadata: [String: Any] = [:]
if let attributes = document.documentAttributes {
    if let title = attributes[PDFDocumentAttribute.titleAttribute] as? String, !title.isEmpty {
        metadata["title"] = title
    }
    if let author = attributes[PDFDocumentAttribute.authorAttribute] as? String, !author.isEmpty {
        metadata["author"] = author
    }
    if let subject = attributes[PDFDocumentAttribute.subjectAttribute] as? String, !subject.isEmpty {
        metadata["subject"] = subject
    }
    if let creation = attributes[PDFDocumentAttribute.creationDateAttribute] as? Date {
        metadata["creation_date"] = ISO8601DateFormatter().string(from: creation)
    }
}

let output: [String: Any] = [
    "page_count": pageCount,
    "pages": pages,
    "metadata": metadata
]
writeJSONAndExit(output, code: 0)
