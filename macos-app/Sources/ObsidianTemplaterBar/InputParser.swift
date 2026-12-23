import Foundation

enum EntryKind {
    case doi, isbn, ais

    /// The obsidian-templater.py flag that takes this kind of entry.
    var flag: String {
        switch self {
        case .doi: return "-doi"
        case .isbn: return "-isbn"
        case .ais: return "-ais"
        }
    }
}

struct Entry {
    let text: String
    let kind: EntryKind
}

enum InputParser {
    // Same rule as is_ais_paper in batch_process.sh
    private static let aisPrefix = try! NSRegularExpression(
        pattern: "^(icis|amcis|ecis|pacis|hicss|misqe|jais|cais|misq)[0-9]*")

    /// One entry per non-empty line; lines starting with # are ignored.
    static func parse(_ input: String) -> [Entry] {
        input.split(whereSeparator: \.isNewline).compactMap { rawLine in
            let line = rawLine.trimmingCharacters(in: .whitespaces)
            if line.isEmpty || line.hasPrefix("#") { return nil }
            if isAIS(line) { return Entry(text: line, kind: .ais) }
            return Entry(text: line, kind: isISBN(line) ? .isbn : .doi)
        }
    }

    static func isAIS(_ line: String) -> Bool {
        if line.contains("aisel.aisnet.org") { return true }
        let range = NSRange(line.startIndex..., in: line)
        return aisPrefix.firstMatch(in: line, range: range) != nil
    }

    // Same rule as is_isbn in batch_process.sh
    private static let isbnPrefix = try! NSRegularExpression(
        pattern: "^isbn(-1[03])?:?\\s*", options: .caseInsensitive)
    private static let isbnDigits = try! NSRegularExpression(pattern: "^([0-9]{9}[0-9Xx]|[0-9]{13})$")

    static func isISBN(_ line: String) -> Bool {
        let stripped = isbnPrefix.stringByReplacingMatches(
            in: line, range: NSRange(line.startIndex..., in: line), withTemplate: "")
        let compact = stripped.filter { $0 != "-" && $0 != " " }
        return isbnDigits.firstMatch(in: compact, range: NSRange(compact.startIndex..., in: compact)) != nil
    }
}
