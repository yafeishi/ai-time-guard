import CryptoKit
import Foundation

// The key and data arrive on stdin so the key never appears in process arguments.
let input = FileHandle.standardInput.readDataToEndOfFile()
guard input.count >= 32, CommandLine.arguments.count == 2 else { exit(1) }
let key = SymmetricKey(data: input.prefix(32))
let payload = Data(input.dropFirst(32))
do {
    switch CommandLine.arguments[1] {
    case "seal":
        guard let sealed = try AES.GCM.seal(payload, using: key).combined else { exit(1) }
        FileHandle.standardOutput.write(sealed)
    case "open":
        let box = try AES.GCM.SealedBox(combined: payload)
        FileHandle.standardOutput.write(try AES.GCM.open(box, using: key))
    default:
        exit(1)
    }
} catch {
    exit(1)
}
