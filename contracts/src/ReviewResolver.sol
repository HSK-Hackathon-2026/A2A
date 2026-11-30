// SPDX-License-Identifier: MIT
pragma solidity 0.8.28;

/// @dev The attestation EAS hands to a schema resolver (eas-contracts Common.sol, same field order).
struct Attestation {
    bytes32 uid;
    bytes32 schema;
    uint64 time;
    uint64 expirationTime;
    uint64 revocationTime;
    bytes32 refUID;
    address recipient;
    address attester;
    bool revocable;
    bytes data;
}

/// @title ReviewResolver — EAS schema resolver for reviews of paid agent calls
/// @notice A review is written to EAS (predeployed on HashKey Chain) as an attestation under a schema that points
/// here. This contract decides which attestations that schema accepts:
///  - only attestations under this resolver's own schema (`schemaUid`), revocable and without expiry;
///  - only an attester the owner registered may write (the market's review gate, which has checked off-chain that
///    the payment exists, is settled, and that the reviewer is its payer);
///  - one review per payment, for good: a revoked review does not free the payment for another one;
///  - the score is 1 to 5, the seller is the attestation's recipient, and a seller cannot be its own payer.
///  - every review names the settlement transaction of its payment (`paymentTx` on `paymentChainId`) and the
///    amount paid, so anyone can look the payment up and check the review against it.
/// It also keeps a per-seller count and score sum. These are the raw record: every review that stands counts
/// the same here, while the market's credit tiers apply further rules off-chain (minimum amount, a cap per payer).
/// @dev The owner only manages attesters. Keep the owner key apart from the attester key: an attester key that
/// leaks can write and revoke reviews until the owner removes it. After removal it can do neither, so reviews it
/// wrote can no longer be revoked, and what it revoked before stays revoked.
contract ReviewResolver {
    /// @notice The EAS schema this resolver expects. `paymentRef` is the keccak256 of the market's id for the
    /// paid call; `paymentTx` and `paymentChainId` say where the payment settled; `amountMicros` is the price
    /// paid in millionths of a US dollar; `reasonHash` commits to the review text, which stays off-chain.
    string public constant SCHEMA =
        "bytes32 paymentRef,bytes32 paymentTx,uint64 paymentChainId,address seller,address payer,uint64 amountMicros,uint8 score,bytes32 reasonHash";
    string public constant version = "1.0.0";

    address public immutable eas;
    /// @notice UID of the one schema this resolver serves: keccak256(abi.encodePacked(SCHEMA, this, true)).
    bytes32 public immutable schemaUid;
    address public owner;
    address public pendingOwner;

    mapping(address => bool) public isAttester;
    /// @notice paymentRef => uid of its review; `REVOKED` once that review was revoked; zero if never reviewed.
    mapping(bytes32 => bytes32) public reviewOf;
    bytes32 public constant REVOKED = bytes32(uint256(1));
    mapping(address => uint64) public reviewCount; // seller => reviews that stand
    mapping(address => uint64) public scoreSum; // seller => sum of their scores

    struct Review {
        bytes32 paymentRef;
        bytes32 paymentTx;
        uint64 paymentChainId;
        address seller;
        address payer;
        uint64 amountMicros;
        uint8 score;
        bytes32 reasonHash;
    }

    event AttesterSet(address indexed attester, bool allowed);
    event OwnershipTransferStarted(address indexed owner, address indexed pendingOwner);
    event OwnershipTransferred(address indexed previousOwner, address indexed newOwner);
    event ReviewRecorded(
        bytes32 indexed paymentRef,
        address indexed seller,
        address indexed payer,
        uint8 score,
        uint64 amountMicros,
        bytes32 paymentTx,
        uint64 paymentChainId,
        bytes32 uid
    );
    event ReviewRevoked(bytes32 indexed paymentRef, address indexed seller, bytes32 uid);

    error NotEAS();
    error NotOwner();
    error NotAttester();
    error NotPayable();
    error ZeroAddress();
    error BadData();
    error BadScore();
    error SelfReview();
    error RecipientNotSeller();
    error AlreadyReviewed();
    error UnknownReview();
    error WrongSchema();
    error BadTerms();

    modifier onlyEAS() {
        if (msg.sender != eas) revert NotEAS();
        _;
    }

    modifier onlyOwner() {
        if (msg.sender != owner) revert NotOwner();
        _;
    }

    constructor(address eas_, address owner_, address attester) {
        if (eas_ == address(0) || owner_ == address(0)) revert ZeroAddress();
        eas = eas_;
        schemaUid = keccak256(abi.encodePacked(SCHEMA, address(this), true));
        owner = owner_;
        emit OwnershipTransferred(address(0), owner_);
        if (attester != address(0)) {
            isAttester[attester] = true;
            emit AttesterSet(attester, true);
        }
    }

    // ------------------------------------------------------------------ ISchemaResolver
    receive() external payable {
        revert NotPayable();
    }

    function isPayable() external pure returns (bool) {
        return false;
    }

    function attest(Attestation calldata attestation) external payable onlyEAS returns (bool) {
        if (msg.value != 0) revert NotPayable();
        _record(attestation);
        return true;
    }

    function multiAttest(Attestation[] calldata attestations, uint256[] calldata values)
        external
        payable
        onlyEAS
        returns (bool)
    {
        if (msg.value != 0) revert NotPayable();
        if (attestations.length != values.length) revert BadData();
        for (uint256 i = 0; i < attestations.length; ++i) {
            if (values[i] != 0) revert NotPayable();
            _record(attestations[i]);
        }
        return true;
    }

    function revoke(Attestation calldata attestation) external payable onlyEAS returns (bool) {
        if (msg.value != 0) revert NotPayable();
        _unrecord(attestation);
        return true;
    }

    function multiRevoke(Attestation[] calldata attestations, uint256[] calldata values)
        external
        payable
        onlyEAS
        returns (bool)
    {
        if (msg.value != 0) revert NotPayable();
        if (attestations.length != values.length) revert BadData();
        for (uint256 i = 0; i < attestations.length; ++i) {
            if (values[i] != 0) revert NotPayable();
            _unrecord(attestations[i]);
        }
        return true;
    }

    // ------------------------------------------------------------------ views
    /// @notice Average score of a seller's standing reviews, times 100 (0 when there are none).
    function averageTimes100(address seller) external view returns (uint256) {
        uint256 n = reviewCount[seller];
        return n == 0 ? 0 : (uint256(scoreSum[seller]) * 100) / n;
    }

    // ------------------------------------------------------------------ owner
    function setAttester(address attester, bool allowed) external onlyOwner {
        if (attester == address(0)) revert ZeroAddress();
        isAttester[attester] = allowed;
        emit AttesterSet(attester, allowed);
    }

    function transferOwnership(address newOwner) external onlyOwner {
        pendingOwner = newOwner;
        emit OwnershipTransferStarted(owner, newOwner);
    }

    function acceptOwnership() external {
        if (msg.sender != pendingOwner) revert NotOwner();
        emit OwnershipTransferred(owner, msg.sender);
        owner = msg.sender;
        pendingOwner = address(0);
    }

    // ------------------------------------------------------------------ rules
    function _decode(bytes calldata data) private pure returns (Review memory r) {
        if (data.length != 256) revert BadData(); // eight static fields, nothing more
        r = abi.decode(data, (Review));
    }

    function _record(Attestation calldata a) private {
        // anyone can register another schema that points here; only ours counts
        if (a.schema != schemaUid) revert WrongSchema();
        // a review never expires and can always be withdrawn, so the counts here and EAS's view stay the same
        if (a.expirationTime != 0 || !a.revocable) revert BadTerms();
        if (!isAttester[a.attester]) revert NotAttester();
        Review memory r = _decode(a.data);
        if (r.paymentRef == bytes32(0) || r.seller == address(0) || r.payer == address(0)) revert BadData();
        // a review without a payment to point at, or of a payment of nothing, is not a review of a paid call
        if (r.paymentTx == bytes32(0) || r.paymentChainId == 0 || r.amountMicros == 0) revert BadData();
        if (r.score < 1 || r.score > 5) revert BadScore();
        if (r.seller == r.payer) revert SelfReview();
        if (a.recipient != r.seller) revert RecipientNotSeller();
        if (reviewOf[r.paymentRef] != bytes32(0)) revert AlreadyReviewed();
        reviewOf[r.paymentRef] = a.uid;
        reviewCount[r.seller] += 1;
        scoreSum[r.seller] += r.score;
        emit ReviewRecorded(r.paymentRef, r.seller, r.payer, r.score, r.amountMicros, r.paymentTx, r.paymentChainId, a.uid);
    }

    function _unrecord(Attestation calldata a) private {
        // EAS lets only the original attester revoke; a key the owner removed may not undo reviews either
        if (!isAttester[a.attester]) revert NotAttester();
        Review memory r = _decode(a.data);
        if (a.uid == bytes32(0) || reviewOf[r.paymentRef] != a.uid) revert UnknownReview();
        reviewOf[r.paymentRef] = REVOKED; // still set: the payment cannot be reviewed again, nor revoked twice
        reviewCount[r.seller] -= 1;
        scoreSum[r.seller] -= r.score;
        emit ReviewRevoked(r.paymentRef, r.seller, a.uid);
    }
}
