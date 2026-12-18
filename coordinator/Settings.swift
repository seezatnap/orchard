import AppKit
import Foundation
import Security

struct Settings: Codable, Equatable {
  var port = "8787"
  var network = false
  var hostname = ProcessInfo.processInfo.hostName
  var certificate = ""
  var privateKey = ""
  var passphrase = ""
  var admin = Settings.newKey()
  var database = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
    .appendingPathComponent("Orchard Coordinator/orchard.db").path
  var autoStart = false
  var keepAwake = true
  var useR2 = false
  var account = ""
  var bucket = ""
  var accessKey = ""
  var secretKey = ""
  var endpoint = ""
  var region = "auto"
  var fileGB = "100"
  var jobGB = "250"
  var budgetGB = "1000"
  var days = "30"

  // Existing Keychain records omit these optional fields.
  private var savedLocalBudgetMiB: String?
  private var savedLocalDays: String?
  var localBudgetMiB: String {
    get { savedLocalBudgetMiB ?? "0" }
    set { savedLocalBudgetMiB = newValue }
  }
  var localDays: String {
    get { savedLocalDays ?? "0" }
    set { savedLocalDays = newValue }
  }

  static func newKey() -> String {
    var rng = SystemRandomNumberGenerator()
    return (0..<32).map { _ in String(format: "%02x", UInt8.random(in: 0...255, using: &rng)) }
      .joined()
  }
  var address: String {
    let base = network ? "https://" + hostname : "http://127.0.0.1"
    if (network && port == "443") || (!network && port == "80") { return base }
    return base + ":" + port
  }
  var r2: [String: String] {
    guard useR2 else { return [:] }
    return [
      "ACCOUNT_ID": account, "BUCKET": bucket, "ACCESS_KEY_ID": accessKey,
      "SECRET_ACCESS_KEY": secretKey, "ENDPOINT": endpoint, "REGION": region,
      "FILE_GB": fileGB, "JOB_GB": jobGB, "BUDGET_GB": budgetGB, "DAYS": days,
    ]
  }
  var cors: String {
    let policy: [[String: Any]] = [
      [
        "AllowedOrigins": [address], "AllowedMethods": ["PUT", "GET", "HEAD"],
        "AllowedHeaders": ["Content-Type", "Content-MD5", "Range"], "ExposeHeaders": ["ETag"],
        "MaxAgeSeconds": 3600,
      ]
    ]
    let json = try! JSONSerialization.data(
      withJSONObject: policy, options: [.prettyPrinted, .sortedKeys, .withoutEscapingSlashes])
    return String(decoding: json, as: UTF8.self)
  }

  var serverProblem: String? {
    guard let p = Int(port), (1...65535).contains(p), String(p) == port else {
      return "Choose a port between 1 and 65535."
    }
    guard (32...512).contains(admin.utf8.count), admin.utf8.allSatisfy({ (33...126).contains($0) })
    else {
      return "Generate an admin key or enter 32–512 printable ASCII characters without spaces."
    }
    guard database.hasPrefix("/"), !database.hasSuffix("/") else {
      return "Choose a database file."
    }
    if network {
      guard hostname.range(of: #"^[a-zA-Z0-9][a-zA-Z0-9.\-]*$"#, options: .regularExpression) != nil
      else {
        return "Enter the certificate hostname or IPv4 address without a scheme or port."
      }
      guard FileManager.default.isReadableFile(atPath: certificate),
        FileManager.default.isReadableFile(atPath: privateKey)
      else {
        return "Choose a PEM certificate chain and matching private key."
      }
    }
    return nil
  }
  var storageProblem: String? {
    guard [localBudgetMiB, localDays].allSatisfy({
      (0...1_000_000_000).contains(Int($0) ?? -1)
    }) else { return "Use whole numbers from 0 to 1,000,000,000 for local storage limits." }
    if !useR2 { return nil }
    if endpoint.isEmpty
      && account.range(of: #"^[a-fA-F0-9]{32}$"#, options: .regularExpression) == nil
    {
      return "Enter the 32-character Cloudflare account ID or a custom endpoint."
    }
    if !endpoint.isEmpty {
      guard let url = URL(string: endpoint), let host = url.host,
        url.scheme == "https"
          || (url.scheme == "http" && ["127.0.0.1", "localhost"].contains(host)),
        url.user == nil, url.password == nil, url.query == nil, url.fragment == nil,
        url.path.isEmpty || url.path == "/"
      else { return "Use an HTTPS endpoint without a bucket or path." }
    }
    if bucket.range(of: #"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$"#, options: .regularExpression) == nil
    {
      return "Enter a valid bucket name."
    }
    if [accessKey, secretKey].contains(where: { $0.isEmpty || $0.contains(where: \.isWhitespace) })
    {
      return "Enter the bucket access key ID and secret access key."
    }
    guard
      [fileGB, jobGB, budgetGB, days].allSatisfy({ (1...1_000_000_000).contains(Int($0) ?? 0) }),
      (Int(fileGB) ?? 0) <= 167
    else { return "Use whole positive limits and a file limit of at most 167 GB." }
    return nil
  }
  func payload(test: Bool, updateFailure: String?) throws -> Data {
    var fields: [String: Any] = ["action": test ? "test" : "start", "r2": r2]
    if !test {
      fields["managedUpdates"] = true
      fields["updateFailure"] = updateFailure
      fields["database"] = database
      fields["localBudgetMiB"] = localBudgetMiB
      fields["localDays"] = localDays
      fields["admin"] = admin
      fields["port"] = port
      fields["access"] = network ? "https" : "local"
      if network {
        fields["certificate"] = certificate
        fields["privateKey"] = privateKey
        fields["passphrase"] = passphrase
      }
    }
    return try JSONSerialization.data(withJSONObject: fields) + Data([10])
  }
}

enum Preferences {
  private static let lookup: [String: Any] = [
    kSecClass as String: kSecClassGenericPassword,
    kSecAttrService as String: "dev.orchard.coordinator",
    kSecAttrAccount as String: "configuration-v1",
  ]
  private static func check(_ status: OSStatus) throws {
    guard status == errSecSuccess else {
      throw NSError(domain: NSOSStatusErrorDomain, code: Int(status))
    }
  }
  static func read() throws -> Settings? {
    var query = lookup
    query[kSecReturnData as String] = true
    var item: CFTypeRef?
    let status = SecItemCopyMatching(query as CFDictionary, &item)
    if status == errSecItemNotFound { return nil }
    try check(status)
    return try JSONDecoder().decode(Settings.self, from: item as? Data ?? Data())
  }
  static func write(_ settings: Settings) throws {
    let patch = [kSecValueData as String: try JSONEncoder().encode(settings)]
    let status = SecItemUpdate(lookup as CFDictionary, patch as CFDictionary)
    if status == errSecItemNotFound {
      var entry = lookup
      entry[kSecValueData as String] = patch[kSecValueData as String]
      try check(SecItemAdd(entry as CFDictionary, nil))
    } else {
      try check(status)
    }
  }
}
